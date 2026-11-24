"""Pipecat Cloud-compatible Public API: /v1/public/{agent}/start, session proxy, WS & telephony."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, WebSocket
from pipecat_k8s_common.auth import (
    mint_session_token,
    sign_internal_request,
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
        headers.update(sign_internal_request(ctx.settings.internal_auth_secret, raw))
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{claimed.base_url}/activate",
            content=raw,
            headers=headers,
        )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Agent pod failed activation ({resp.status_code}): {resp.text}",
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
    agent = await ctx.k8s.get_agent(agent_name, namespace=ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")

    spec = agent.spec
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
    activate_req = ActivatePodRequest(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        body=req.body,
        maxDurationSeconds=spec.session.maxDurationSeconds,
        idleTimeoutSeconds=spec.session.idleTimeoutSeconds,
        gatewayCallbackUrl=callback_url,
    )
    response = StartSessionResponse(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        podName=claimed.pod_name,
        revision=claimed.revision,
    )

    try:
        if transport == TransportType.LIVEKIT:
            creds = await ctx.livekit.provision(
                session_id=session_id,
                agent_name=agent_name,
                room_name=req.livekitRoomName,
                participant_identity=req.livekitParticipantIdentity,
                ttl_seconds=spec.session.maxDurationSeconds + 300,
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
        # Roll back pod claim if provisioning or activation fails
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
    await _require_public_auth(ctx, request, authorization)

    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is None or claimed.agent_name != agent_name:
        raise HTTPException(status_code=404, detail="Active session not found")

    target_url = f"{claimed.base_url}/{path.lstrip('/')}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    body = await request.body()
    forward_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in {"host", "content-length", "connection", "authorization"}
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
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
) -> None:
    """Ingress endpoint for Twilio, Telnyx, Plivo, and Exotel Media Streams."""
    if provider not in TELEPHONY_PROVIDERS:
        await websocket.close(code=1008, reason=f"Unsupported provider: {provider}")
        return

    ctx = _get_ctx(websocket)
    await websocket.accept()

    try:
        resolved_agent, call_data, buffered = await read_telephony_handshake(
            websocket, provider=provider, query_agent=agent
        )
    except TimeoutError:
        await websocket.close(code=1008, reason="Timed out waiting for telephony start event")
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
