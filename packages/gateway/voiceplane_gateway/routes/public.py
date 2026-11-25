"""Pipecat Cloud-compatible Public API: /v1/public/{agent}/start, session proxy, WS & telephony."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import posixpath
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, WebSocket
from voiceplane_common.auth import (
    constant_time_compare,
    mint_callback_token,
    mint_session_token,
    verify_bearer_token,
    verify_session_token,
)
from voiceplane_common.constants import TELEPHONY_PROVIDERS as _TELEPHONY_PROVIDER_TUPLE
from voiceplane_common.constants import TransportType
from voiceplane_common.crd import compute_revision
from voiceplane_common.models import (
    ActivatePodRequest,
    StartSessionRequest,
    StartSessionResponse,
)
from voiceplane_common.state import ws_token_used_key

from voiceplane_gateway.auth_service import (
    Principal,
    authenticate_public,
    enforce_concrete_namespace,
    enforce_namespace_access,
    enforce_registered_namespace,
    enforce_workload_namespace,
    resolve_target_namespace,
)
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.deps import Ctx, get_ctx
from voiceplane_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_STARTED
from voiceplane_gateway.pool_manager import (
    ClaimedPod,
    ColdStartTimeoutError,
    PoolSaturatedError,
)
from voiceplane_gateway.rate_limit import client_ip, enforce_rate_limit
from voiceplane_gateway.session_lifecycle import (
    callback_token_secret,
    client_session_token_key,
    new_session_secret,
    runner_access_token_key,
    runner_command_headers,
)
from voiceplane_gateway.timeline_privacy import (
    META_CAPTURE_TOOL_PAYLOADS,
    META_CAPTURE_TRANSCRIPTS,
)
from voiceplane_gateway.transports import daily, livekit, moq, sip, smallwebrtc, websocket
from voiceplane_gateway.transports.livekit import livekit_room_for as livekit_room_for
from voiceplane_gateway.transports.livekit import livekit_room_lock_key
from voiceplane_gateway.transports.session import SessionStart
from voiceplane_gateway.transports.websocket import (
    build_telephony_webhook_response,
    http_to_ws,
    proxy_websocket_to_pod,
    read_telephony_handshake,
)
from voiceplane_gateway.webhooks import emit_event

logger = logging.getLogger("voiceplane_gateway.routes.public")

router = APIRouter()

TELEPHONY_PROVIDERS = set(_TELEPHONY_PROVIDER_TUPLE)
_RESERVED_RUNNER_PATHS = frozenset({"activate", "stop", "status", "healthz", "ws"})
_STRIPPED_PROXY_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
        "authorization",
        "cookie",
        "x-voiceplane-signature",
        "x-voiceplane-timestamp",
        "x-voiceplane-nonce",
        "x-voiceplane-sig-version",
        "x-voiceplane-callback-token",
        "x-voiceplane-session-token",
        "x-voiceplane-proxy-secret",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
    }
)


# One session-start step per transport (see transports/session.py).
_PREPARE_TRANSPORT = {
    TransportType.LIVEKIT: livekit.prepare,
    TransportType.DAILY: daily.prepare,
    TransportType.WEBSOCKET: websocket.prepare,
    TransportType.SMALLWEBRTC: smallwebrtc.prepare,
    TransportType.SIP: sip.prepare,
    TransportType.MOQ: moq.prepare,
}


def _verify_twilio_ws_signature(auth_token: str, full_url: str, signature: str | None) -> bool:
    """Validate Twilio X-Twilio-Signature (HMAC-SHA1 base64 of exact request URL)."""
    if not auth_token or not signature:
        return False
    digest = hmac.new(auth_token.encode("utf-8"), full_url.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


@dataclass
class _TelephonyAuthResult:
    ok: bool
    allowed_namespaces: tuple[str, ...] = ()
    token_agent: str | None = None
    token_namespace: str | None = None


async def _resolve_org_to_namespace(ctx: GatewayContext, org_or_ns: str | None) -> str:
    """Resolve an organization slug or Kubernetes namespace to a concrete workload namespace."""
    if not org_or_ns or org_or_ns in ("default", ctx.settings.agents_namespace):
        target_ns = ctx.settings.agents_namespace
    else:
        proj = await ctx.sessions.get_project_by_org(org_or_ns)
        target_ns = proj.namespace if proj is not None else org_or_ns
    enforce_workload_namespace(target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    return target_ns


async def _authenticate_telephony_ws(
    ctx: GatewayContext,
    websocket: WebSocket,
    provider: str,
    token: str | None,
) -> _TelephonyAuthResult:
    """Authenticate an inbound telephony WebSocket connection and return tenant scope."""
    # 1. Twilio HMAC-SHA1 signature validation when configured
    if provider == "twilio" and ctx.settings.twilio_auth_token:
        sig = websocket.headers.get("x-twilio-signature")
        ws_base = http_to_ws(ctx.settings.gateway_public_url.rstrip("/"))
        qs = f"?{websocket.url.query}" if websocket.url.query else ""
        full_url = f"{ws_base}{websocket.url.path}{qs}"
        if _verify_twilio_ws_signature(ctx.settings.twilio_auth_token, full_url, sig):
            return _TelephonyAuthResult(
                ok=True, allowed_namespaces=tuple(ctx.settings.parsed_static_key_namespaces())
            )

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

    static_scope = tuple(ctx.settings.parsed_static_key_namespaces())
    if candidate:
        if ctx.settings.telephony_auth_secret and constant_time_compare(
            candidate, ctx.settings.telephony_auth_secret
        ):
            return _TelephonyAuthResult(ok=True, allowed_namespaces=static_scope)
        env_keys = ctx.settings.parsed_public_keys() + ctx.settings.parsed_private_keys()
        if env_keys and verify_bearer_token(f"Bearer {candidate}", env_keys):
            return _TelephonyAuthResult(ok=True, allowed_namespaces=static_scope)
        db_key = await ctx.sessions.verify_api_key(candidate, allowed_types=("public", "private"))
        if db_key is not None:
            return _TelephonyAuthResult(
                ok=True,
                allowed_namespaces=tuple(db_key.allowedNamespaces or []),
            )
        payload = verify_session_token(ctx.settings.session_token_secret, candidate)
        if payload is not None:
            tok_agent = str(payload.get("ag")) if payload.get("ag") else None
            tok_ns = str(payload.get("ns")) if payload.get("ns") else None
            if not tok_agent or not tok_ns:
                return _TelephonyAuthResult(ok=False)
            # Single use: a webhook-minted token cannot be replayed for more calls (L3)
            jti = str(payload.get("jti") or "")
            ttl = max(1, int(payload.get("exp", 0)) - int(time.time()))
            if not jti or not await ctx.redis.set(ws_token_used_key(jti), "1", nx=True, ex=ttl):
                return _TelephonyAuthResult(ok=False)
            return _TelephonyAuthResult(
                ok=True,
                allowed_namespaces=(tok_ns,),
                token_agent=tok_agent,
                token_namespace=tok_ns,
            )
        return _TelephonyAuthResult(ok=False)

    # 3. No credentials supplied -> deny unless in explicit development mode with no auth set
    has_auth = (
        ctx.settings.auth_mode != "optional"
        or bool(ctx.settings.telephony_auth_secret)
        or bool(ctx.settings.twilio_auth_token)
        or bool(ctx.settings.parsed_public_keys())
        or await ctx.sessions.has_active_keys("public")
    )
    return _TelephonyAuthResult(ok=not has_auth, allowed_namespaces=("*",))


async def _public_principal(
    request: Request, authorization: str | None = Header(default=None)
) -> Principal:
    """Public API caller (API key, user JWT or dashboard cookie; see ``authenticate_public``)."""
    return await authenticate_public(get_ctx(request), request, authorization)


async def _runner_headers(ctx: GatewayContext, session_id: str) -> dict[str, str]:
    token = await ctx.redis.get(runner_access_token_key(session_id))
    return {"X-Voiceplane-Session-Token": token} if token else {}


async def _activate_claimed_pod(
    ctx: GatewayContext,
    claimed: ClaimedPod,
    activate_req: ActivatePodRequest,
) -> None:
    raw = activate_req.model_dump_json().encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(
        runner_command_headers(ctx, claimed.namespace, claimed.pod_name, raw, "/activate")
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


async def _enforce_org_session_quotas(ctx: GatewayContext, namespace: str) -> None:
    """Enforce per-organization concurrent session and monthly usage quotas (HTTP 429)."""
    quota = await ctx.sessions.get_org_quota(namespace)
    if quota is None:
        return
    usage = await ctx.sessions.compute_org_usage(namespace)
    if (
        quota.max_concurrent_sessions is not None
        and usage.activeSessions >= quota.max_concurrent_sessions
    ):
        await emit_event(
            ctx,
            "quota.exceeded",
            {
                "namespace": namespace,
                "quota": "maxConcurrentSessions",
                "limit": quota.max_concurrent_sessions,
                "used": usage.activeSessions,
            },
            namespace=namespace,
        )
        raise HTTPException(
            status_code=429,
            detail=(
                f"Organization '{namespace}' reached maxConcurrentSessions quota "
                f"({usage.activeSessions}/{quota.max_concurrent_sessions})"
            ),
            headers={
                "X-Quota-Type": "maxConcurrentSessions",
                "X-Quota-Limit": str(quota.max_concurrent_sessions),
                "X-Quota-Used": str(usage.activeSessions),
            },
        )
    if (
        quota.max_monthly_sessions is not None
        and usage.monthlySessions >= quota.max_monthly_sessions
    ):
        await emit_event(
            ctx,
            "quota.exceeded",
            {
                "namespace": namespace,
                "quota": "maxMonthlySessions",
                "limit": quota.max_monthly_sessions,
                "used": usage.monthlySessions,
            },
            namespace=namespace,
        )
        raise HTTPException(
            status_code=429,
            detail=(
                f"Organization '{namespace}' reached maxMonthlySessions quota "
                f"({usage.monthlySessions}/{quota.max_monthly_sessions} for {usage.month})"
            ),
            headers={
                "X-Quota-Type": "maxMonthlySessions",
                "X-Quota-Limit": str(quota.max_monthly_sessions),
                "X-Quota-Used": str(usage.monthlySessions),
            },
        )
    if (
        quota.max_monthly_minutes is not None
        and usage.monthlyMinutes >= float(quota.max_monthly_minutes)
    ):
        await emit_event(
            ctx,
            "quota.exceeded",
            {
                "namespace": namespace,
                "quota": "maxMonthlyMinutes",
                "limit": quota.max_monthly_minutes,
                "used": usage.monthlyMinutes,
            },
            namespace=namespace,
        )
        raise HTTPException(
            status_code=429,
            detail=(
                f"Organization '{namespace}' reached maxMonthlyMinutes quota "
                f"({usage.monthlyMinutes:.1f}/{quota.max_monthly_minutes} min for {usage.month})"
            ),
            headers={
                "X-Quota-Type": "maxMonthlyMinutes",
                "X-Quota-Limit": str(quota.max_monthly_minutes),
                "X-Quota-Used": str(usage.monthlyMinutes),
            },
        )


def _select_release_track(
    spec: Any, canary_header: str | None = None
) -> tuple[str | None, str]:
    """Choose (target_revision_override, release_track) based on canary weight or header."""
    canary = getattr(spec, "canary", None)
    stable_rev = compute_revision(spec)
    if canary is None or canary.weight <= 0 or canary.revision == stable_rev:
        return None, "stable"

    override = (canary_header or "").strip().lower()
    if override in ("always", "canary", "true", "1"):
        return canary.revision, "canary"
    if override in ("never", "stable", "false", "0"):
        return stable_rev, "stable"

    if canary.weight >= 100 or secrets.randbelow(100) < canary.weight:
        return canary.revision, "canary"
    return stable_rev, "stable"


async def _start_agent_session(
    ctx: GatewayContext,
    agent_name: str,
    req: StartSessionRequest,
    namespace: str | None = None,
    telephony_provider: str | None = None,
    call_data: dict[str, Any] | None = None,
    canary_header: str | None = None,
) -> tuple[StartSessionResponse, ClaimedPod]:
    ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(ns)
    await enforce_registered_namespace(ctx, ns)
    await _enforce_org_session_quotas(ctx, ns)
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

    # M13: every transport honours the agent's enabled flag before any pod or provider
    # resource is claimed.
    _transport_enabled = {
        TransportType.LIVEKIT: spec.transports.livekit.enabled,
        TransportType.DAILY: spec.transports.daily.enabled,
        TransportType.WEBSOCKET: spec.transports.websocket.enabled,
        TransportType.SMALLWEBRTC: spec.transports.smallwebrtc.enabled,
        TransportType.SIP: spec.transports.sip.enabled,
        TransportType.MOQ: spec.transports.moq.enabled,
    }
    if not _transport_enabled.get(transport, False):
        raise HTTPException(
            status_code=403,
            detail=f"Transport '{transport.value}' is not enabled for '{agent_name}'",
        )

    target_revision, release_track = _select_release_track(spec, canary_header=canary_header)
    session_id = str(uuid.uuid4())
    try:
        claimed = await ctx.pool.claim_pod(
            namespace=ns,
            agent=agent_name,
            spec=spec,
            session_id=session_id,
            target_revision=target_revision,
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
    token_ttl = spec.session.maxDurationSeconds + 600
    callback_token = mint_callback_token(
        secret=callback_token_secret(ctx),
        session_id=session_id,
        pod_name=claimed.pod_name,
        ttl_seconds=token_ttl,
    )
    # Two independent per-session secrets: one the gateway presents to the runner on every
    # proxied request (M3), one the client presents to the session proxy (C3).
    runner_token = new_session_secret()
    client_token = new_session_secret()
    await ctx.redis.set(runner_access_token_key(session_id), runner_token, ex=token_ttl)
    await ctx.redis.set(client_session_token_key(session_id), client_token, ex=token_ttl)
    activate_req = ActivatePodRequest(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        body=req.body,
        maxDurationSeconds=spec.session.maxDurationSeconds,
        idleTimeoutSeconds=spec.session.idleTimeoutSeconds,
        gatewayCallbackUrl=callback_url,
        callbackToken=callback_token,
        sessionAccessToken=runner_token,
        captureTranscripts=spec.observability.captureTranscripts,
        captureToolPayloads=spec.observability.captureToolPayloads,
    )
    response = StartSessionResponse(
        sessionId=session_id,
        agentName=agent_name,
        transport=transport,
        podName=claimed.pod_name,
        revision=claimed.revision,
        releaseTrack=release_track,
        sessionToken=client_token,
    )

    start = SessionStart(
        ctx=ctx,
        agent_name=agent_name,
        namespace=ns,
        spec=spec,
        session_id=session_id,
        req=req,
        activate=activate_req,
        response=response,
        telephony_provider=telephony_provider,
        call_data=call_data,
    )
    try:
        await _PREPARE_TRANSPORT[transport](start)
        await _activate_claimed_pod(ctx, claimed, activate_req)
    except Exception:
        # Roll back pod claim and room lock if provisioning or activation fails
        if start.locked_livekit_room:
            await ctx.redis.delete(livekit_room_lock_key(start.locked_livekit_room))
        await ctx.redis.delete(
            runner_access_token_key(session_id), client_session_token_key(session_id)
        )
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
            "releaseTrack": release_track,
            "roomName": response.roomName,
            "telephonyProvider": telephony_provider,
            META_CAPTURE_TRANSCRIPTS: spec.observability.captureTranscripts,
            META_CAPTURE_TOOL_PAYLOADS: spec.observability.captureToolPayloads,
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
            "revision": claimed.revision,
            "releaseTrack": release_track,
            "transport": transport.value,
            "claimType": claimed.claim_type,
        },
        namespace=ns,
    )
    return response, claimed


async def _start_public_session(
    ctx: GatewayContext,
    request: Request,
    principal: Principal,
    agent_name: str,
    req: StartSessionRequest,
    org_or_ns: str | None,
    canary_header: str | None,
) -> StartSessionResponse:
    raw_ns = resolve_target_namespace(
        principal, org_or_ns, ctx.settings.agents_namespace, action="start an agent session"
    )
    enforce_concrete_namespace(raw_ns, "start an agent session")
    target_ns = await _resolve_org_to_namespace(ctx, raw_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_rate_limit(
        ctx.redis,
        bucket=f"start:{target_ns}:{agent_name}",
        identifier=f"{principal.subject}:{client_ip(request)}",
        limit_per_minute=ctx.settings.rate_limit_start_rpm,
    )
    response, _ = await _start_agent_session(
        ctx, agent_name, req, namespace=target_ns, canary_header=canary_header
    )
    return response


@router.post("/v1/public/{agent_name}/start", response_model=StartSessionResponse)
async def start_session(
    agent_name: str,
    req: StartSessionRequest,
    request: Request,
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    org: str | None = Query(default=None),
    x_voiceplane_canary: str | None = Header(default=None, alias="X-Voiceplane-Canary"),
    principal: Principal = Depends(_public_principal),
) -> StartSessionResponse:
    return await _start_public_session(
        ctx, request, principal, agent_name, req, namespace or org, x_voiceplane_canary
    )


@router.post("/v1/public/orgs/{org}/{agent_name}/start", response_model=StartSessionResponse)
async def start_org_session(
    org: str,
    agent_name: str,
    req: StartSessionRequest,
    request: Request,
    ctx: Ctx,
    x_voiceplane_canary: str | None = Header(default=None, alias="X-Voiceplane-Canary"),
    principal: Principal = Depends(_public_principal),
) -> StartSessionResponse:
    """Explicit organization-scoped session start endpoint."""
    return await _start_public_session(
        ctx, request, principal, agent_name, req, org, x_voiceplane_canary
    )


# Response media types the session proxy passes through as-is. Everything else is served as an
# inert download in a CSP sandbox so tenant bot code can never run script on the dashboard origin.
_PROXY_PASSTHROUGH_TYPES = frozenset(
    {
        "application/json",
        "application/sdp",
        "application/trickle-ice-sdpfrag",
        "text/plain",
    }
)
_PROXY_RESPONSE_HEADER_ALLOWLIST = frozenset(
    {"location", "etag", "accept-patch", "link", "cache-control", "retry-after"}
)


async def _authenticate_session_proxy(
    ctx: GatewayContext,
    request: Request,
    session_id: str,
    authorization: str | None,
) -> Principal | None:
    """Session proxy auth (C3): Bearer only -- never the dashboard cookie.

    Accepts the per-session ``sessionToken`` from the start response (returns ``None``: the
    token itself is the scope), or an API key / user JWT passed explicitly as Bearer.
    """
    bearer = (authorization or "").strip()
    if bearer.lower().startswith("bearer "):
        candidate = bearer.split(" ", 1)[1].strip()
        expected = await ctx.redis.get(client_session_token_key(session_id))
        if expected and constant_time_compare(candidate, expected):
            return None
    if not bearer:
        raise HTTPException(
            status_code=401,
            detail="Session proxy requires 'Authorization: Bearer <sessionToken or API key>'",
        )
    return await authenticate_public(ctx, request, authorization, allow_cookie=False)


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
    ctx = get_ctx(request)
    principal = await _authenticate_session_proxy(ctx, request, session_id, authorization)

    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is None or claimed.agent_name != agent_name:
        raise HTTPException(status_code=404, detail="Active session not found")
    if principal is not None:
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

    target_url = f"{claimed.base_url}/{quote(normalized_path, safe='/')}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    body = await request.body()
    forward_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _STRIPPED_PROXY_HEADERS
    }
    forward_headers.update(await _runner_headers(ctx, session_id))

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        upstream = await client.request(
            method=request.method,
            url=target_url,
            content=body,
            headers=forward_headers,
        )

    proxy_prefix = f"/v1/public/{agent_name}/sessions/{session_id}"
    raw_type = upstream.headers.get("content-type") or ""
    base_type = raw_type.split(";", 1)[0].strip().lower()
    passthrough = base_type in _PROXY_PASSTHROUGH_TYPES
    resp = Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=raw_type if passthrough else "application/octet-stream",
    )
    # Allowlisted headers only: Set-Cookie and friends from tenant code are dropped.
    for k, v in upstream.headers.multi_items():
        lk = k.lower()
        if lk not in _PROXY_RESPONSE_HEADER_ALLOWLIST:
            continue
        if lk == "location":
            if not v.startswith("/") or v.startswith("//"):
                continue
            v = f"{proxy_prefix}{v}"
        resp.headers.append(k, v)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; frame-ancestors 'none'"
    resp.headers["Cache-Control"] = "no-store"
    if not passthrough:
        resp.headers["Content-Disposition"] = "attachment"
    return resp


@router.websocket("/ws/session/{session_id}")
async def websocket_session_proxy(
    websocket: WebSocket,
    session_id: str,
    token: str | None = Query(default=None),
) -> None:
    """Authenticate one-time WS token and proxy bidirectional frames to the claimed pod."""
    ctx = get_ctx(websocket)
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
    if payload.get("ag") and payload.get("ag") != claimed.agent_name:
        await websocket.close(code=1008, reason="Session token agent mismatch")
        return
    if payload.get("ns") and payload.get("ns") != claimed.namespace:
        await websocket.close(code=1008, reason="Session token organization mismatch")
        return

    await websocket.accept()
    await proxy_websocket_to_pod(
        websocket,
        f"{claimed.ws_base_url}/ws/{session_id}",
        pod_headers=await _runner_headers(ctx, session_id),
    )


@router.websocket("/ws/{provider}")
async def websocket_telephony_proxy(
    websocket: WebSocket,
    provider: str,
    agent: str | None = Query(default=None),
    namespace: str | None = Query(default=None),
    org: str | None = Query(default=None),
    token: str | None = Query(default=None),
) -> None:
    """Authenticated ingress endpoint for all 7 Pipecat telephony Media Streams providers."""
    if provider not in TELEPHONY_PROVIDERS:
        await websocket.close(code=1008, reason=f"Unsupported provider: {provider}")
        return

    ctx = get_ctx(websocket)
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

    auth_res = await _authenticate_telephony_ws(ctx, websocket, provider, token)
    if not auth_res.ok:
        await websocket.close(code=1008, reason="Authentication required for telephony WebSocket")
        return

    await websocket.accept()

    requested_org = namespace or org
    try:
        resolved_agent, call_data, buffered = await read_telephony_handshake(
            websocket,
            provider=provider,
            query_agent=agent,
            query_namespace=requested_org,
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

    # Enforce token-bound agent & organization isolation
    if auth_res.token_agent and resolved_agent != auth_res.token_agent:
        await websocket.close(code=1008, reason="Session token is not valid for target agent")
        return

    raw_org = requested_org or call_data.get("namespace") or auth_res.token_namespace
    try:
        resolved_ns = await _resolve_org_to_namespace(ctx, str(raw_org) if raw_org else None)
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail))
        return

    if auth_res.token_namespace and resolved_ns != auth_res.token_namespace:
        await websocket.close(
            code=1008, reason="Session token is not valid for target organization"
        )
        return
    if "*" not in auth_res.allowed_namespaces and resolved_ns not in auth_res.allowed_namespaces:
        await websocket.close(
            code=1008, reason="Credentials are not authorized for target organization"
        )
        return

    try:
        start_resp, claimed = await _start_agent_session(
            ctx,
            agent_name=resolved_agent,
            req=StartSessionRequest(transport=TransportType.WEBSOCKET),
            namespace=resolved_ns,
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
        pod_headers=await _runner_headers(ctx, start_resp.sessionId),
    )


async def _handle_telephony_webhook(
    *,
    ctx: GatewayContext,
    agent_name: str,
    provider: str,
    org_or_ns: str | None,
    request: Request,
    token: str | None,
    authorization: str | None,
) -> Response:
    if provider not in TELEPHONY_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported telephony provider: {provider}")

    principal: Principal | None = None
    if not (
        token
        and ctx.settings.telephony_auth_secret
        and constant_time_compare(token, ctx.settings.telephony_auth_secret)
    ):
        principal = await authenticate_public(ctx, request, authorization)

    ns = await _resolve_org_to_namespace(ctx, org_or_ns)
    if principal is not None:
        enforce_namespace_access(principal, ns)

    agent = await ctx.k8s.get_agent(agent_name, namespace=ns)
    if agent is None:
        raise HTTPException(
            status_code=404, detail=f"Agent '{agent_name}' not found in organization '{ns}'"
        )
    if (
        not agent.spec.transports.websocket.enabled
        or provider not in agent.spec.transports.websocket.telephonyProviders
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Telephony provider '{provider}' is not enabled for '{agent_name}'",
        )

    ws_base = http_to_ws(ctx.settings.gateway_public_url.rstrip("/"))
    ws_url = f"{ws_base}/ws/{provider}"
    ws_token = mint_session_token(
        secret=ctx.settings.session_token_secret,
        session_id=f"tel-{uuid.uuid4().hex[:12]}",
        agent_name=agent_name,
        namespace=ns,
        ttl_seconds=180,
    )
    body, media_type = build_telephony_webhook_response(
        provider=provider,
        ws_url=ws_url,
        agent_name=agent_name,
        token=ws_token,
        namespace=ns,
    )
    return Response(content=body, media_type=media_type)


@router.api_route(
    "/v1/public/webhooks/{org}/{agent_name}/{provider}",
    methods=["GET", "POST"],
)
async def pcc_telephony_inbound_webhook(
    org: str,
    agent_name: str,
    provider: str,
    request: Request,
    token: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> Response:
    """Pipecat Cloud-compatible org-scoped inbound telephony webhook."""
    return await _handle_telephony_webhook(
        ctx=get_ctx(request),
        agent_name=agent_name,
        provider=provider,
        org_or_ns=org,
        request=request,
        token=token,
        authorization=authorization,
    )


@router.api_route(
    "/v1/public/{agent_name}/telephony/{provider}/webhook",
    methods=["GET", "POST"],
)
async def telephony_inbound_webhook(
    agent_name: str,
    provider: str,
    request: Request,
    namespace: str | None = Query(default=None),
    token: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> Response:
    """Backwards-compatible alias for org-scoped inbound telephony webhook."""
    return await _handle_telephony_webhook(
        ctx=get_ctx(request),
        agent_name=agent_name,
        provider=provider,
        org_or_ns=namespace,
        request=request,
        token=token,
        authorization=authorization,
    )
