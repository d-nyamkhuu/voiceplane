"""Pipecat Cloud-compatible Public API: /v1/public/{agent}/start, session proxy, WS & telephony."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import posixpath
import re
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, WebSocket
from pipecat_k8s_common.auth import (
    constant_time_compare,
    mint_callback_token,
    mint_session_token,
    sign_internal_request,
    verify_bearer_token,
    verify_session_token,
)
from pipecat_k8s_common.constants import TransportType
from pipecat_k8s_common.models import (
    ActivatePodRequest,
    StartSessionRequest,
    StartSessionResponse,
)
from pipecat_k8s_common.state import ws_token_used_key

from pipecat_k8s_gateway.auth_service import (
    Principal,
    authenticate_public,
    enforce_namespace_access,
    enforce_workload_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_STARTED
from pipecat_k8s_gateway.pool_manager import (
    ClaimedPod,
    ColdStartTimeoutError,
    PoolSaturatedError,
)
from pipecat_k8s_gateway.rate_limit import client_ip, enforce_rate_limit
from pipecat_k8s_gateway.transports.smallwebrtc import resolve_ice_servers
from pipecat_k8s_gateway.transports.websocket import (
    proxy_websocket_to_pod,
    read_telephony_handshake,
)
from pipecat_k8s_gateway.webhooks import emit_event

logger = logging.getLogger("pipecat_k8s_gateway.routes.public")

router = APIRouter()

TELEPHONY_PROVIDERS = {"twilio", "telnyx", "plivo", "exotel"}
_ROOM_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_RESERVED_RUNNER_PATHS = frozenset({"activate", "stop", "status", "healthz", "ws"})
_STRIPPED_PROXY_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "authorization",
        "cookie",
        "x-pipecat-signature",
        "x-pipecat-timestamp",
        "x-pipecat-nonce",
        "x-pipecat-sig-version",
        "x-pipecat-callback-token",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)


def _livekit_room_lock_key(room_name: str) -> str:
    return f"pipecat:lkroom:{room_name}"


def _verify_twilio_ws_signature(auth_token: str, full_url: str, signature: str | None) -> bool:
    """Validate Twilio X-Twilio-Signature (HMAC-SHA1 base64 of exact request URL)."""
    if not auth_token or not signature:
        return False
    digest = hmac.new(auth_token.encode("utf-8"), full_url.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


async def _authenticate_telephony_ws(
    ctx: GatewayContext,
    websocket: WebSocket,
    provider: str,
    token: str | None,
) -> bool:
    """Authenticate an inbound telephony WebSocket connection."""
    # 1. Twilio HMAC-SHA1 signature validation when configured
    if provider == "twilio" and ctx.settings.twilio_auth_token:
        sig = websocket.headers.get("x-twilio-signature")
        ws_base = _http_to_ws(ctx.settings.gateway_public_url.rstrip("/"))
        qs = f"?{websocket.url.query}" if websocket.url.query else ""
        full_url = f"{ws_base}{websocket.url.path}{qs}"
        if _verify_twilio_ws_signature(ctx.settings.twilio_auth_token, full_url, sig):
            return True

    # 2. Explicit token query param or Authorization: Bearer header
    candidate = token
    if not candidate:
        auth_hdr = websocket.headers.get("authorization")
        if auth_hdr:
            parts = auth_hdr.strip().split(" ", 1)
            candidate = (
                parts[1].strip()
                if len(parts) == 2 and parts[0].lower() == "bearer"
                else auth_hdr.strip()
            )

    if candidate:
        if ctx.settings.telephony_auth_secret and constant_time_compare(
            candidate, ctx.settings.telephony_auth_secret
        ):
            return True
        env_keys = ctx.settings.parsed_public_keys() + ctx.settings.parsed_private_keys()
        if env_keys and verify_bearer_token(f"Bearer {candidate}", env_keys):
            return True
        db_key = await ctx.sessions.verify_api_key(candidate, allowed_types=("public", "private"))
        if db_key is not None:
            return True
        return verify_session_token(ctx.settings.session_token_secret, candidate) is not None

    # 3. No credentials supplied -> deny in enforced mode or whenever any auth is configured
    has_auth = (
        ctx.settings.auth_mode == "enforced"
        or bool(ctx.settings.telephony_auth_secret)
        or bool(ctx.settings.twilio_auth_token)
        or bool(ctx.settings.parsed_public_keys())
        or await ctx.sessions.has_active_keys("public")
    )
    return not has_auth


def _get_ctx(request_or_ws: Request | WebSocket) -> GatewayContext:
    return request_or_ws.app.state.ctx


async def _require_public_auth(
    ctx: GatewayContext, request: Request, authorization: str | None
) -> Principal:
    return await authenticate_public(ctx, request, authorization)


def _http_to_ws(url: str) -> str:
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    return url


async def _activate_claimed_pod(
    ctx: GatewayContext,
    claimed: ClaimedPod,
    activate_req: ActivatePodRequest,
) -> None:
    raw = activate_req.model_dump_json().encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if ctx.settings.internal_auth_secret:
        headers.update(
            sign_internal_request(
                ctx.settings.internal_auth_secret, raw, method="POST", path="/activate"
            )
        )
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        resp = await client.post(
            f"{claimed.base_url}/activate",
            content=raw,
            headers=headers,
        )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Agent pod failed activation ({resp.status_code})",
            )


async def _start_agent_session(
    ctx: GatewayContext,
    agent_name: str,
    req: StartSessionRequest,
    namespace: str | None = None,
    telephony_provider: str | None = None,
    call_data: dict[str, Any] | None = None,
) -> tuple[StartSessionResponse, ClaimedPod]:
    ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(ns)
    agent = await ctx.k8s.get_agent(agent_name, namespace=ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")

    spec = agent.spec
    if telephony_provider and (
        not spec.transports.websocket.enabled
        or telephony_provider not in spec.transports.websocket.telephonyProviders
    ):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Telephony provider '{telephony_provider}' is not enabled for '{agent_name}'"
            ),
        )

    # Resolve transport: explicit flags take precedence, then transport field, then agent default
    if req.createDailyRoom:
        transport = TransportType.DAILY
    elif req.createLiveKitRoom:
        transport = TransportType.LIVEKIT
    elif telephony_provider:
        transport = TransportType.WEBSOCKET
    elif req.transport is not None:
        transport = req.transport
    else:
        transport = spec.transports.default

    session_id = str(uuid.uuid4())
    try:
        claimed = await ctx.pool.claim_pod(
            namespace=ns, agent=agent_name, spec=spec, session_id=session_id
        )
    except PoolSaturatedError as exc:
        await emit_event(
            ctx,
            "pool.saturated_429",
            {"agentName": agent_name, "namespace": ns, "maxAgents": spec.scaling.maxAgents},
            namespace=ns,
        )
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ColdStartTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc

    internal_base = ctx.settings.gateway_internal_url.rstrip("/")
    callback_url = f"{internal_base}/internal/sessions/{session_id}/complete"
    cb_secret = ctx.settings.internal_auth_secret or ctx.settings.session_token_secret
    callback_token = mint_callback_token(
        secret=cb_secret,
        session_id=session_id,
        pod_name=claimed.pod_name,
        ttl_seconds=spec.session.maxDurationSeconds + 600,
    )
    activate_req = ActivatePodRequest(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        body=req.body,
        maxDurationSeconds=spec.session.maxDurationSeconds,
        idleTimeoutSeconds=spec.session.idleTimeoutSeconds,
        gatewayCallbackUrl=callback_url,
        callbackToken=callback_token,
    )
    response = StartSessionResponse(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        podName=claimed.pod_name,
        revision=claimed.revision,
    )

    locked_lk_room: str | None = None
    try:
        if transport == TransportType.LIVEKIT:
            if req.livekitRoomName:
                raw_room = req.livekitRoomName.strip()
                if not _ROOM_NAME_RE.match(raw_room):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Invalid livekitRoomName format "
                            "(allowed: [a-zA-Z0-9_-], max 64 chars)"
                        ),
                    )
                scoped_room = (
                    raw_room if raw_room.startswith(f"{ns}-") else f"{ns}-{raw_room}"
                )
            else:
                scoped_room = f"{ns}-{agent_name}-{session_id[:12]}"

            room_ttl = spec.session.maxDurationSeconds + 300
            acquired = await ctx.redis.set(
                _livekit_room_lock_key(scoped_room), session_id, nx=True, ex=room_ttl
            )
            if not acquired:
                raise HTTPException(
                    status_code=409,
                    detail="Requested LiveKit room is already active",
                )
            locked_lk_room = scoped_room

            creds = await ctx.livekit.provision(
                session_id=session_id,
                agent_name=agent_name,
                room_name=scoped_room,
                participant_identity=req.livekitParticipantIdentity,
                ttl_seconds=room_ttl,
            )
            activate_req.livekitUrl = creds.internal_url
            activate_req.livekitToken = creds.bot_token
            activate_req.roomName = creds.room_name
            response.livekitUrl = creds.client_url
            response.livekitToken = creds.user_token
            response.roomName = creds.room_name

        elif transport == TransportType.DAILY:
            creds = await ctx.daily.provision(
                session_id=session_id,
                room_properties=req.dailyRoomProperties,
                ttl_seconds=spec.session.maxDurationSeconds + 300,
            )
            activate_req.dailyRoom = creds.room_url
            activate_req.dailyToken = creds.bot_token
            response.dailyRoom = creds.room_url
            response.dailyToken = creds.user_token

        elif transport == TransportType.WEBSOCKET:
            ws_token = mint_session_token(
                secret=ctx.settings.session_token_secret,
                session_id=session_id,
                agent_name=agent_name,
                ttl_seconds=120,
            )
            activate_req.wsToken = ws_token
            activate_req.telephonyProvider = telephony_provider
            activate_req.callData = call_data
            ws_base = _http_to_ws(ctx.settings.gateway_public_url.rstrip("/"))
            response.wsToken = ws_token
            response.wsUrl = f"{ws_base}/ws/session/{session_id}?token={ws_token}"

        elif transport == TransportType.SMALLWEBRTC:
            ice_servers = resolve_ice_servers(spec, ctx.settings.parsed_ice_servers())
            activate_req.iceServers = ice_servers
            pub = ctx.settings.gateway_public_url.rstrip("/")
            response.offerUrl = f"{pub}/v1/public/{agent_name}/sessions/{session_id}/api/offer"
            response.iceServers = ice_servers

        await _activate_claimed_pod(ctx, claimed, activate_req)
    except Exception:
        # Roll back pod claim and room lock if provisioning or activation fails
        if locked_lk_room:
            await ctx.redis.delete(_livekit_room_lock_key(locked_lk_room))
        await ctx.pool.release_pod(
            session_id=session_id,
            namespace=ns,
            agent=agent_name,
            pod_name=claimed.pod_name,
            revision=claimed.revision,
        )
        raise

    await ctx.sessions.create_session(
        session_id=session_id,
        agent_name=agent_name,
        namespace=ns,
        pod_name=claimed.pod_name,
        revision=claimed.revision,
        transport=transport.value,
        metadata={
            "claimType": claimed.claim_type,
            "roomName": response.roomName,
            "telephonyProvider": telephony_provider,
        },
    )
    SESSIONS_STARTED.labels(
        agent=agent_name, transport=transport.value, claim_type=claimed.claim_type
    ).inc()
    SESSIONS_ACTIVE.labels(agent=agent_name).inc()
    await emit_event(
        ctx,
        "session.started",
        {
            "sessionId": session_id,
            "agentName": agent_name,
            "namespace": ns,
            "podName": claimed.pod_name,
            "transport": transport.value,
            "claimType": claimed.claim_type,
        },
        namespace=ns,
    )
    return response, claimed


@router.post("/v1/public/{agent_name}/start", response_model=StartSessionResponse)
async def start_session(
    agent_name: str,
    req: StartSessionRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> StartSessionResponse:
    ctx = _get_ctx(request)
    principal = await _require_public_auth(ctx, request, authorization)
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    await enforce_rate_limit(
        ctx.redis,
        bucket=f"start:{target_ns}:{agent_name}",
        identifier=f"{principal.subject}:{client_ip(request)}",
        limit_per_minute=ctx.settings.rate_limit_start_rpm,
    )
    response, _ = await _start_agent_session(ctx, agent_name, req, namespace=target_ns)
    return response


@router.api_route(
    "/v1/public/{agent_name}/sessions/{session_id}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
)
async def proxy_session_http(
    agent_name: str,
    session_id: str,
    path: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> Response:
    """Proxy HTTP requests (SmallWebRTC /api/offer or custom bot RPCs) to the active pod."""
    ctx = _get_ctx(request)
    principal = await _require_public_auth(ctx, request, authorization)

    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is None or claimed.agent_name != agent_name:
        raise HTTPException(status_code=404, detail="Active session not found")
    enforce_namespace_access(principal, claimed.namespace)

    # Normalize path and block traversal or access to Runner internal control endpoints
    raw_segments = [seg for seg in path.replace("\\", "/").split("/") if seg]
    if any(seg in (".", "..") for seg in raw_segments):
        raise HTTPException(status_code=400, detail="Invalid proxy path")
    normalized_path = posixpath.normpath("/" + "/".join(raw_segments)).lstrip("/")
    first_segment = normalized_path.split("/", 1)[0].lower()
    if not normalized_path or first_segment in _RESERVED_RUNNER_PATHS:
        raise HTTPException(
            status_code=403,
            detail="Access to internal runner control endpoints via session proxy is forbidden",
        )

    target_url = f"{claimed.base_url}/{normalized_path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    body = await request.body()
    forward_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _STRIPPED_PROXY_HEADERS
    }

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        upstream = await client.request(
            method=request.method,
            url=target_url,
            content=body,
            headers=forward_headers,
        )

    excluded = {"content-encoding", "transfer-encoding", "connection", "content-length"}
    resp_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in excluded}
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=upstream.headers.get("content-type"),
    )


@router.websocket("/ws/session/{session_id}")
async def websocket_session_proxy(
    websocket: WebSocket,
    session_id: str,
    token: str | None = Query(default=None),
) -> None:
    """Authenticate one-time WS token and proxy bidirectional frames to the claimed pod."""
    ctx = _get_ctx(websocket)
    if not token:
        await websocket.close(code=1008, reason="Missing session token")
        return

    payload = verify_session_token(ctx.settings.session_token_secret, token)
    if not payload or payload.get("sid") != session_id:
        await websocket.close(code=1008, reason="Invalid or expired session token")
        return

    # Enforce one-time token replay protection
    jti = payload.get("jti", "")
    if jti:
        was_set = await ctx.redis.set(ws_token_used_key(jti), "1", nx=True, ex=300)
        if not was_set:
            await websocket.close(code=1008, reason="Session token already used")
            return

    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is None:
        await websocket.close(code=1008, reason="Active session not found")
        return

    await websocket.accept()
    await proxy_websocket_to_pod(websocket, f"{claimed.ws_base_url}/ws/{session_id}")


@router.websocket("/ws/{provider}")
async def websocket_telephony_proxy(
    websocket: WebSocket,
    provider: str,
    agent: str | None = Query(default=None),
    token: str | None = Query(default=None),
) -> None:
    """Authenticated ingress endpoint for Twilio, Telnyx, Plivo, and Exotel Media Streams."""
    if provider not in TELEPHONY_PROVIDERS:
        await websocket.close(code=1008, reason=f"Unsupported provider: {provider}")
        return

    ctx = _get_ctx(websocket)
    try:
        await enforce_rate_limit(
            ctx.redis,
            bucket=f"ws_telephony:{provider}",
            identifier=client_ip(websocket),
            limit_per_minute=ctx.settings.rate_limit_start_rpm,
        )
    except HTTPException:
        await websocket.close(code=1013, reason="Rate limit exceeded")
        return

    if not await _authenticate_telephony_ws(ctx, websocket, provider, token):
        await websocket.close(code=1008, reason="Authentication required for telephony WebSocket")
        return

    await websocket.accept()

    try:
        resolved_agent, call_data, buffered = await read_telephony_handshake(
            websocket, provider=provider, query_agent=agent
        )
    except TimeoutError:
        await websocket.close(code=1008, reason="Timed out waiting for telephony start event")
        return
    except ValueError as exc:
        await websocket.close(code=1009, reason=str(exc))
        return

    if not resolved_agent:
        await websocket.close(code=1008, reason="Could not determine target agent from handshake")
        return

    try:
        start_resp, claimed = await _start_agent_session(
            ctx,
            agent_name=resolved_agent,
            req=StartSessionRequest(transport=TransportType.WEBSOCKET),
            telephony_provider=provider,
            call_data=call_data,
        )
    except HTTPException as exc:
        await websocket.close(code=1013 if exc.status_code == 429 else 1011, reason=str(exc.detail))
        return

    await proxy_websocket_to_pod(
        websocket,
        f"{claimed.ws_base_url}/ws/{start_resp.sessionId}",
        initial_frames=buffered,
    )
