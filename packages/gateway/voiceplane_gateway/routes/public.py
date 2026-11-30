"""Pipecat Cloud-compatible Public API: /v1/public/{agent}/start, session proxy, WS & telephony."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import posixpath
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, quote

import httpx
import websockets.exceptions as websockets_exceptions
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, WebSocket
from voiceplane_common.auth import (
    constant_time_compare,
    mint_callback_token,
    mint_session_token,
    verify_bearer_token,
    verify_session_token,
)
from voiceplane_common.constants import ROLE_LEVEL, ReusePolicy, TransportType
from voiceplane_common.constants import TELEPHONY_PROVIDERS as _TELEPHONY_PROVIDER_TUPLE
from voiceplane_common.crd import compute_canary_revision, compute_revision
from voiceplane_common.models import (
    ActivatePodRequest,
    OutboundDialRequest,
    OutboundDialResponse,
    SessionEventInput,
    SessionRecordResponse,
    SessionTransferRequest,
    SessionTransferResponse,
    StartSessionRequest,
    StartSessionResponse,
)
from voiceplane_common.state import ws_token_used_key

from voiceplane_gateway.auth_service import (
    Principal,
    authenticate_public,
    enforce_concrete_namespace,
    enforce_min_role,
    enforce_namespace_access,
    enforce_private_credential,
    enforce_registered_namespace,
    enforce_workload_namespace,
    resolve_target_namespace,
)
from voiceplane_gateway.context import GatewayContext, runner_client
from voiceplane_gateway.deps import Ctx, get_ctx
from voiceplane_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_STARTED
from voiceplane_gateway.org_quota import (
    ensure_seeded,
    org_active_sessions_key,
    release_org_session,
    reserve_org_session,
)
from voiceplane_gateway.pool_manager import (
    ClaimedPod,
    ColdStartTimeoutError,
    PoolSaturatedError,
)
from voiceplane_gateway.rate_limit import client_ip, enforce_rate_limit
from voiceplane_gateway.routes.audit import record_audit
from voiceplane_gateway.session_lifecycle import (
    callback_token_secret,
    client_session_token_key,
    finish_session,
    new_session_secret,
    post_runner_command,
    runner_access_token_key,
    runner_command_headers,
)
from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url
from voiceplane_gateway.timeline_privacy import (
    META_CAPTURE_TOOL_PAYLOADS,
    META_CAPTURE_TRANSCRIPTS,
)
from voiceplane_gateway.transports import daily, livekit, moq, sip, smallwebrtc, websocket
from voiceplane_gateway.transports.livekit import (
    livekit_room_for as livekit_room_for,
)
from voiceplane_gateway.transports.livekit import (
    livekit_room_lock_key,
    livekit_sip_dispatched_key,
    mint_livekit_token,
    resolve_agent_livekit_provisioner,
    verify_livekit_webhook_jwt,
)
from voiceplane_gateway.transports.session import SessionStart, collect_agent_secret_config
from voiceplane_gateway.transports.websocket import (
    TelephonyHandshakeDisconnected,
    build_telephony_webhook_response,
    http_to_ws,
    proxy_websocket_to_pod,
    read_telephony_handshake,
    track_proxied_websocket,
)
from voiceplane_gateway.webhooks import emit_event

logger = logging.getLogger("voiceplane_gateway.routes.public")

router = APIRouter()

TELEPHONY_PROVIDERS = set(_TELEPHONY_PROVIDER_TUPLE)
_RESERVED_RUNNER_PATHS = frozenset(
    {"activate", "stop", "status", "healthz", "ws", "dtmf", "transfer"}
)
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


def _verify_twilio_http_signature(
    auth_token: str,
    candidate_urls: list[str],
    form_params: list[tuple[str, str]],
    signature: str | None,
) -> bool:
    """Validate Twilio HTTP webhook X-Twilio-Signature over URL + sorted POST form params."""
    if not auth_token or not signature:
        return False
    sig_clean = signature.strip()
    suffix = "".join(f"{k}{v}" for k, v in sorted(form_params, key=lambda kv: kv[0]))
    for base_url in candidate_urls:
        if not base_url:
            continue
        msg = f"{base_url}{suffix}".encode()
        digest = hmac.new(auth_token.encode("utf-8"), msg, hashlib.sha1).digest()
        expected = base64.b64encode(digest).decode("ascii")
        if hmac.compare_digest(expected, sig_clean):
            return True
    return False


@dataclass
class _TelephonyAuthResult:
    ok: bool
    allowed_namespaces: tuple[str, ...] = ()
    token_agent: str | None = None
    token_namespace: str | None = None
    # Carrier signature verified but no token at handshake time (the carrier may drop the
    # ``<Stream>`` query string): the single-use token must then arrive in the start event's
    # custom parameters.
    token_deferred: bool = False


# Telephony WebSocket tokens are their own type, so a browser ``/ws/session`` token (or a
# webhook token) can never be replayed against a carrier ingress endpoint, and vice versa.
TELEPHONY_WS_TOKEN_TYPE = "telephony"


async def _consume_telephony_token(ctx: GatewayContext, candidate: str) -> _TelephonyAuthResult:
    """Validate a single-use, agent-bound telephony WS token and burn its ``jti``."""
    payload = verify_session_token(
        ctx.settings.session_token_secret, candidate, expected_type=TELEPHONY_WS_TOKEN_TYPE
    )
    if payload is None:
        return _TelephonyAuthResult(ok=False)
    tok_agent = str(payload.get("ag")) if payload.get("ag") else None
    tok_ns = str(payload.get("ns")) if payload.get("ns") else None
    jti = str(payload.get("jti") or "")
    if not tok_agent or not tok_ns or not jti:
        return _TelephonyAuthResult(ok=False)
    # Single use: a webhook-minted token cannot be replayed for more calls
    ttl = max(1, int(payload.get("exp", 0)) - int(time.time()))
    if not await ctx.redis.set(ws_token_used_key(jti), "1", nx=True, ex=ttl):
        return _TelephonyAuthResult(ok=False)
    return _TelephonyAuthResult(
        ok=True, allowed_namespaces=(tok_ns,), token_agent=tok_agent, token_namespace=tok_ns
    )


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
    """Authenticate an inbound telephony WebSocket connection and return tenant scope.

    * ``?token=`` only accepts the single-use, agent-bound telephony token the gateway puts in
      its own TwiML/XML: URLs end up in carrier consoles and access logs, so long-lived
      secrets and API keys are never accepted there.
    * ``Authorization: Bearer`` accepts that token, the static ``telephony_auth_secret`` or a
      *public* API key. Private (``sk_``) keys are refused on this public ingress.
    * A valid Twilio signature alone is not enough: it covers a constant URL and is
      replayable, so the single-use token is still required, from the query string or, when
      Twilio stripped it, from the start event's custom parameters (``token_deferred``).
    """
    carrier_verified = False
    if provider == "twilio" and ctx.settings.twilio_auth_token:
        sig = websocket.headers.get("x-twilio-signature")
        ws_base = http_to_ws(ctx.settings.gateway_public_url.rstrip("/"))
        qs = f"?{websocket.url.query}" if websocket.url.query else ""
        full_url = f"{ws_base}{websocket.url.path}{qs}"
        carrier_verified = _verify_twilio_ws_signature(
            ctx.settings.twilio_auth_token, full_url, sig
        )

    if token:
        return await _consume_telephony_token(ctx, token)

    header_cred: str | None = None
    auth_hdr = websocket.headers.get("authorization")
    if auth_hdr:
        parts = auth_hdr.strip().split(" ", 1)
        header_cred = (
            parts[1].strip()
            if len(parts) == 2 and parts[0].lower() == "bearer"
            else auth_hdr.strip()
        )

    static_scope = tuple(ctx.settings.parsed_static_key_namespaces())
    if header_cred:
        if ctx.settings.telephony_auth_secret and constant_time_compare(
            header_cred, ctx.settings.telephony_auth_secret
        ):
            return _TelephonyAuthResult(ok=True, allowed_namespaces=static_scope)
        env_public = ctx.settings.parsed_public_keys()
        if env_public and verify_bearer_token(f"Bearer {header_cred}", env_public):
            return _TelephonyAuthResult(ok=True, allowed_namespaces=static_scope)
        db_key = await ctx.sessions.verify_api_key(header_cred, allowed_types=("public",))
        # A viewer-role key starts no sessions, here or on /v1/public/{agent}/start.
        if db_key is not None and ROLE_LEVEL.get(db_key.role, 0) >= ROLE_LEVEL["operator"]:
            return _TelephonyAuthResult(
                ok=True,
                allowed_namespaces=tuple(db_key.allowedNamespaces or []),
            )
        return await _consume_telephony_token(ctx, header_cred)

    if carrier_verified:
        return _TelephonyAuthResult(ok=True, token_deferred=True)

    # No credentials supplied -> deny unless in explicit development mode with no auth set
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
    try:
        async with runner_client(ctx) as client:
            resp = await client.post(
                f"{claimed.base_url}/activate",
                content=raw,
                headers=headers,
                timeout=15.0,
            )
    except httpx.ConnectError as exc:
        # Never reached the runner: safe to try another pod.
        raise RunnerActivationError(
            f"Agent pod unreachable during activation: {type(exc).__name__}",
            retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        # A timeout may mean /activate landed: retrying on another pod could run the same
        # session twice, so don't.
        raise RunnerActivationError(
            f"Agent pod did not answer activation: {type(exc).__name__}", retryable=False
        ) from exc
    if resp.status_code >= 400:
        # 409 ("pod is not warm") and 503 are the pod's state, not the request: another pod
        # may take it. A 4xx validation error would fail the same way everywhere.
        raise RunnerActivationError(
            f"Agent pod failed activation ({resp.status_code})",
            runner_status=resp.status_code,
            retryable=resp.status_code in (409, 503),
        )


class RunnerActivationError(HTTPException):
    """``/activate`` failed. Keeps the runner's status and whether another pod may be tried."""

    def __init__(
        self, detail: str, *, runner_status: int | None = None, retryable: bool = False
    ) -> None:
        super().__init__(status_code=502, detail=detail)
        self.runner_status = runner_status
        self.retryable = retryable


async def _best_effort_event(
    ctx: GatewayContext, event: str, data: dict[str, Any], *, namespace: str
) -> None:
    """Emit a webhook event without letting a webhook/DB failure change the HTTP outcome."""
    try:
        await emit_event(ctx, event, data, namespace=namespace)
    except Exception as exc:
        logger.warning("Emitting %s event failed: %s", event, exc)


async def _best_effort_audit(
    ctx: GatewayContext, request: Request, *args: Any, **kwargs: Any
) -> None:
    """Audit an action that already happened (a call placed, a transfer done): a failed audit
    write is logged, never turned into an error the client would retry."""
    try:
        await record_audit(ctx, request, *args, **kwargs)
    except Exception as exc:
        logger.warning("Audit write for %s failed: %s", kwargs.get("action"), exc)


async def _enforce_org_session_quotas(
    ctx: GatewayContext,
    namespace: str,
    *,
    session_id: str | None = None,
    reservation_ttl: int = 0,
) -> None:
    """Enforce per-organization concurrent session and monthly usage quotas (HTTP 429).

    With ``session_id`` the concurrent-session slot is reserved atomically (released by
    :func:`release_org_session` in finish_session or on rollback), so concurrent starts can't
    all pass on the same stale count.
    """
    quota = await ctx.sessions.get_org_quota(namespace)
    if quota is None:
        return
    usage = await ctx.sessions.compute_org_usage(namespace)
    over_concurrent = False
    used_concurrent = usage.activeSessions
    if quota.max_concurrent_sessions is not None:
        if session_id is not None:
            if usage.activeSessions and not await ctx.redis.exists(
                org_active_sessions_key(namespace)
            ):
                active = await ctx.sessions.list_sessions(
                    status="active",
                    namespace=namespace,
                    limit=quota.max_concurrent_sessions + 50,
                )
                await ensure_seeded(
                    ctx.redis,
                    namespace,
                    [s.sessionId for s in active],
                    ttl_seconds=reservation_ttl,
                )
            granted, used_concurrent = await reserve_org_session(
                ctx.redis,
                namespace,
                session_id,
                limit=quota.max_concurrent_sessions,
                db_active=usage.activeSessions,
                ttl_seconds=reservation_ttl,
            )
            over_concurrent = not granted
        else:
            over_concurrent = usage.activeSessions >= quota.max_concurrent_sessions
    if over_concurrent:
        usage.activeSessions = used_concurrent
        await _best_effort_event(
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
    monthly_sessions_over = (
        quota.max_monthly_sessions is not None
        and usage.monthlySessions >= quota.max_monthly_sessions
    )
    monthly_minutes_over = quota.max_monthly_minutes is not None and usage.monthlyMinutes >= float(
        quota.max_monthly_minutes
    )
    if session_id is not None and (monthly_sessions_over or monthly_minutes_over):
        await release_org_session(ctx.redis, namespace, session_id)
    if monthly_sessions_over:
        await _best_effort_event(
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
    if monthly_minutes_over:
        await _best_effort_event(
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


def _select_release_track(spec: Any, canary_header: str | None = None) -> tuple[str | None, str]:
    """Choose (target_revision_override, release_track) based on canary weight or header.

    Pass both to ``claim_pod``: a cold-start waiter re-resolves the track's revision when
    the spec changes during the wait, instead of waiting for a revision that is gone.
    """
    canary = getattr(spec, "canary", None)
    stable_rev = compute_revision(spec)
    canary_rev = compute_canary_revision(spec) if canary is not None else None
    if canary is None or canary_rev is None:
        return None, "stable"

    override = (canary_header or "").strip().lower()
    if override in ("always", "canary", "true", "1"):
        return canary_rev, "canary"
    if override in ("never", "stable", "false", "0"):
        return stable_rev, "stable"

    if canary.weight >= 100 or secrets.randbelow(100) < canary.weight:
        return canary_rev, "canary"
    return stable_rev, "stable"


async def _start_agent_session(
    ctx: GatewayContext,
    agent_name: str,
    req: StartSessionRequest,
    namespace: str | None = None,
    telephony_provider: str | None = None,
    call_data: dict[str, Any] | None = None,
    canary_header: str | None = None,
    trusted_dialout_uri: str | None = None,
) -> tuple[StartSessionResponse, ClaimedPod]:
    ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(ns)
    await enforce_registered_namespace(ctx, ns)
    agent = await ctx.k8s.get_agent_cached(agent_name, namespace=ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")

    spec = agent.spec
    if telephony_provider and (
        not spec.transports.websocket.enabled
        or telephony_provider not in spec.transports.websocket.telephonyProviders
    ):
        raise HTTPException(
            status_code=403,
            detail=(f"Telephony provider '{telephony_provider}' is not enabled for '{agent_name}'"),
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

    # Every transport honours the agent's enabled flag before any pod or provider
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
    token_ttl = spec.session.maxDurationSeconds + 600
    # Reserves the concurrent-session slot atomically; released on any failure below
    # and by finish_session when the call ends.
    await _enforce_org_session_quotas(ctx, ns, session_id=session_id, reservation_ttl=token_ttl)
    try:
        claimed = await ctx.pool.claim_pod(
            namespace=ns,
            agent=agent_name,
            spec=spec,
            session_id=session_id,
            target_revision=target_revision,
            release_track=release_track,
        )
    except BaseException as exc:
        with contextlib.suppress(Exception):
            await release_org_session(ctx.redis, ns, session_id)
        if isinstance(exc, PoolSaturatedError):
            await _best_effort_event(
                ctx,
                "pool.saturated_429",
                {"agentName": agent_name, "namespace": ns, "maxAgents": spec.scaling.maxAgents},
                namespace=ns,
            )
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        if isinstance(exc, ColdStartTimeoutError):
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        raise

    session_created = False
    claimed_held = True
    # Until /activate has been sent the runner is still warm, so a failure before
    # that hands the pod back to the warm pool instead of destroying it.
    activation_sent = False

    async def _rollback() -> None:
        # Roll back session row, pod claim, and provisioned rooms independently so a single
        # cleanup error cannot leak the remaining resources.
        if session_created:
            try:
                await ctx.sessions.delete_session(session_id)
            except Exception:
                logger.warning("Rollback delete_session failed for %s", session_id, exc_info=True)
        if start is not None and start.locked_livekit_room:
            try:
                await ctx.redis.delete(livekit_room_lock_key(start.locked_livekit_room))
            except Exception:
                logger.warning("Rollback LiveKit room lock delete failed for %s", session_id)
        if start is not None and start.daily_room_name:
            try:
                daily_prov = await daily.resolve_agent_daily_provisioner(ctx, agent_name, ns)
                await daily_prov.delete_room_best_effort(start.daily_room_name)
            except Exception:
                logger.warning("Rollback Daily room cleanup failed for %s", start.daily_room_name)
        try:
            await ctx.redis.delete(
                runner_access_token_key(session_id), client_session_token_key(session_id)
            )
        except Exception:
            logger.warning("Rollback token key cleanup failed for %s", session_id)
        try:
            await release_org_session(ctx.redis, ns, session_id)
        except Exception:
            logger.warning("Rollback quota release failed for %s", session_id)
        if claimed_held:
            try:
                await ctx.pool.release_pod(
                    session_id=session_id,
                    namespace=ns,
                    agent=agent_name,
                    pod_name=claimed.pod_name,
                    revision=claimed.revision,
                    reuse_policy=(ReusePolicy.NEVER if activation_sent else ReusePolicy.COOLDOWN),
                    cooldown_seconds=spec.scaling.cooldownSeconds,
                )
            except Exception:
                logger.warning(
                    "Rollback pod release failed for %s", claimed.pod_name, exc_info=True
                )

    start: SessionStart | None = None
    try:
        internal_base = ctx.settings.gateway_internal_url.rstrip("/")
        callback_url = f"{internal_base}/internal/sessions/{session_id}/complete"
        callback_token = mint_callback_token(
            secret=callback_token_secret(ctx),
            session_id=session_id,
            pod_name=claimed.pod_name,
            ttl_seconds=token_ttl,
        )
        # Two independent per-session secrets: one the gateway presents to the runner on every
        # proxied request, one the client presents to the session proxy.
        runner_token = new_session_secret()
        client_token = new_session_secret()
        await ctx.redis.set(runner_access_token_key(session_id), runner_token, ex=token_ttl)
        await ctx.redis.set(client_session_token_key(session_id), client_token, ex=token_ttl)
    except BaseException:
        await _rollback()
        raise
    record_audio = bool(
        req.recordSession if req.recordSession is not None else spec.observability.autoRecord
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
        sessionAccessToken=runner_token,
        captureTranscripts=spec.observability.captureTranscripts,
        captureToolPayloads=spec.observability.captureToolPayloads,
        recordAudio=record_audio,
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
        trusted_dialout_uri=trusted_dialout_uri,
    )
    try:
        await _PREPARE_TRANSPORT[transport](start)
        session_meta: dict[str, Any] = {
            "claimType": claimed.claim_type,
            "releaseTrack": release_track,
            "roomName": response.roomName,
            "telephonyProvider": telephony_provider,
            "autoRecord": record_audio,
            "maxDurationSeconds": spec.session.maxDurationSeconds,
            META_CAPTURE_TRANSCRIPTS: spec.observability.captureTranscripts,
            META_CAPTURE_TOOL_PAYLOADS: spec.observability.captureToolPayloads,
        }
        if start.daily_room_name:
            session_meta["dailyRoomName"] = start.daily_room_name

        # Bug 2.4: persist the SessionRow BEFORE calling /activate so a fast-failing runner's
        # immediate /complete callback never races ahead of session creation.
        await ctx.sessions.create_session(
            session_id=session_id,
            agent_name=agent_name,
            namespace=ns,
            pod_name=claimed.pod_name,
            revision=claimed.revision,
            transport=transport.value,
            metadata=session_meta,
        )
        session_created = True

        activation_sent = True
        try:
            await _activate_claimed_pod(ctx, claimed, activate_req)
        except RunnerActivationError as first_exc:
            if claimed.claim_type != "warm" or not first_exc.retryable:
                raise
            logger.warning(
                "Warm pod %s/%s failed activation (%s); releasing and attempting fresh claim",
                ns,
                claimed.pod_name,
                first_exc.detail,
            )
            await ctx.pool.release_pod(
                session_id=session_id,
                namespace=ns,
                agent=agent_name,
                pod_name=claimed.pod_name,
                revision=claimed.revision,
            )
            claimed_held = False
            try:
                claimed = await ctx.pool.claim_pod(
                    namespace=ns,
                    agent=agent_name,
                    spec=spec,
                    session_id=session_id,
                    target_revision=target_revision,
                    release_track=release_track,
                )
            except (ColdStartTimeoutError, PoolSaturatedError):
                raise first_exc from None
            claimed_held = True
            activate_req.callbackToken = mint_callback_token(
                secret=callback_token_secret(ctx),
                session_id=session_id,
                pod_name=claimed.pod_name,
                ttl_seconds=token_ttl,
            )
            response.podName = claimed.pod_name
            response.revision = claimed.revision
            await ctx.sessions.update_session_pod(
                session_id,
                claimed.pod_name,
                claimed.revision,
                claim_type=claimed.claim_type,
            )
            await _activate_claimed_pod(ctx, claimed, activate_req)
    except BaseException:
        # BaseException: a cancelled request must not leak the claimed pod or the rooms.
        await _rollback()
        raise

    if (
        record_audio
        and transport == TransportType.LIVEKIT
        and ctx.settings.livekit_egress_enabled
        and response.roomName
    ):
        try:
            lk_prov = await resolve_agent_livekit_provisioner(ctx, agent_name, ns)
            if lk_prov is not None:
                egress_info = await lk_prov.start_room_recording(
                    room_name=response.roomName,
                    filepath=f"recordings/{ns}/{session_id}/{response.roomName}.ogg",
                    audio_only=True,
                )
                egress_id = egress_info.get("egress_id")
                if isinstance(egress_id, str) and egress_id:
                    await ctx.sessions.update_session_metadata(
                        session_id, {"egressIds": [egress_id]}
                    )
        except Exception as exc:
            logger.warning(
                "Best-effort autoRecord LiveKit Egress failed for %s: %s", session_id, exc
            )

    SESSIONS_STARTED.labels(
        agent=agent_name, transport=transport.value, claim_type=claimed.claim_type
    ).inc()
    SESSIONS_ACTIVE.labels(agent=agent_name).inc()
    # The session is live now; a webhook failure must not turn that into a 500.
    await _best_effort_event(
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
    enforce_min_role(principal, "operator")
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


def _parse_json_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


_MAX_LIVEKIT_WEBHOOK_BYTES = 1024 * 1024  # 1 MiB


async def _read_webhook_body_limited(request: Request, max_bytes: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > max_bytes:
        raise HTTPException(status_code=413, detail="Webhook payload too large")
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail="Webhook payload too large")
        buf.extend(chunk)
    return bytes(buf)


def _match_sip_dispatch_rule(
    rules: list[Any], *, room_name: str, rule_id: str
) -> tuple[str, str] | None:
    """Find the dispatch rule that created ``room_name`` and return ``(agent, namespace)``.

    Requires an exact ``sip.ruleID`` match: dial-out and warm-transfer SIP participants carry
    no ``sip.ruleID`` and must never match an inbound dispatch rule by room prefix.
    """
    _ = room_name
    if not rule_id:
        return None
    for item in rules:
        if not isinstance(item, dict):
            continue
        rm = _parse_json_metadata(item.get("metadata"))
        agent = str(rm.get("agentName") or rm.get("agent") or "").strip()
        ns = str(rm.get("namespace") or "").strip()
        if not agent or not ns:
            continue
        item_id = str(item.get("sip_dispatch_rule_id") or "")
        if item_id == rule_id:
            return agent, ns
    return None


async def handle_livekit_webhook_request(ctx: GatewayContext, request: Request) -> dict[str, Any]:
    """Authenticate a LiveKit Webhook event and bridge inbound SIP calls to VoiceAgent pods."""
    cfg = ctx.settings
    if not cfg.livekit_enabled or not cfg.livekit_api_key or not cfg.livekit_api_secret:
        raise HTTPException(
            status_code=503, detail="LiveKit webhook credentials are not configured"
        )
    auth_header = request.headers.get("authorization")
    if not auth_header or not auth_header.strip():
        raise HTTPException(status_code=401, detail="Missing LiveKit webhook Authorization header")
    raw_body = await _read_webhook_body_limited(request, _MAX_LIVEKIT_WEBHOOK_BYTES)
    verify_livekit_webhook_jwt(
        raw_body=raw_body,
        authorization=auth_header,
        api_key=cfg.livekit_api_key,
        api_secret=cfg.livekit_api_secret,
    )
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid LiveKit webhook JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid LiveKit webhook payload")

    event = str(payload.get("event") or "")
    # LiveKit emits room_started before the SIP participant joins (with no caller ID or
    # sip.* attributes), followed milliseconds later by participant_joined with full SIP metadata.
    if event != "participant_joined":
        return {"received": True, "dispatched": False, "reason": "ignored_event"}

    room = payload.get("room") if isinstance(payload.get("room"), dict) else {}
    participant = payload.get("participant") if isinstance(payload.get("participant"), dict) else {}
    room_name = str(room.get("name") or "").strip()
    if not room_name:
        return {"received": True, "dispatched": False, "reason": "missing_room"}

    part_attrs = (
        participant.get("attributes") if isinstance(participant.get("attributes"), dict) else {}
    )
    part_kind = participant.get("kind")
    # Only a real SIP participant can be bridged. The room name alone proves nothing: tenants
    # choose their own dispatch-rule prefixes, and gateway web rooms are named by the gateway.
    is_sip = part_kind in ("SIP", "sip", 3, "PARTICIPANT_KIND_SIP") or bool(
        part_attrs.get("sip.callID") or part_attrs.get("sip.trunkID")
    )

    room_meta = _parse_json_metadata(room.get("metadata"))
    part_meta = _parse_json_metadata(participant.get("metadata"))
    agent_name = str(
        part_meta.get("agentName")
        or part_meta.get("agent")
        or room_meta.get("agentName")
        or room_meta.get("agent")
        or part_attrs.get("agentName")
        or ""
    ).strip()
    meta_ns = str(
        part_meta.get("namespace")
        or room_meta.get("namespace")
        or part_attrs.get("namespace")
        or ""
    ).strip()

    sip_rule_id = str(
        part_attrs.get("sip.ruleID") or part_attrs.get("sip.dispatchRuleID") or ""
    ).strip()
    if is_sip and not agent_name and sip_rule_id and ctx.livekit is not None:
        try:
            rules = await ctx.livekit.list_sip_dispatch_rules()
        except Exception as exc:
            # A 5xx makes LiveKit retry the webhook instead of silently dropping the call.
            logger.warning("Listing LiveKit SIP dispatch rules failed: %s", exc)
            raise HTTPException(
                status_code=503, detail="Could not list LiveKit SIP dispatch rules"
            ) from exc
        matched = _match_sip_dispatch_rule(
            rules,
            room_name=room_name,
            rule_id=sip_rule_id,
        )
        if matched is not None:
            # Agent and namespace always come from the same rule.
            agent_name, meta_ns = matched

    if not is_sip or not agent_name:
        return {"received": True, "dispatched": False, "reason": "not_sip_or_no_agent"}

    target_ns = meta_ns or cfg.agents_namespace
    enforce_workload_namespace(target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent_cached(agent_name, namespace=target_ns)
    if agent is None:
        return {"received": True, "dispatched": False, "reason": "agent_not_found"}
    spec = agent.spec
    if not spec.transports.livekit.enabled:
        return {"received": True, "dispatched": False, "reason": "livekit_disabled"}

    # Never dispatch a second bot into a room already owned by a gateway session
    # (e.g. a dial-out or warm-transfer SIP participant joining an active room).
    if await ctx.redis.exists(livekit_room_lock_key(room_name)):
        return {
            "received": True,
            "dispatched": False,
            "reason": "already_dispatched",
            "roomName": room_name,
        }

    session_id = str(uuid.uuid4())
    lock_ttl = spec.session.maxDurationSeconds + 300
    lock_key = livekit_sip_dispatched_key(room_name)
    # Take the idempotency lock before the quota check, so the bot's own join (and LiveKit
    # webhook retries) can't produce spurious 429s and quota.exceeded events.
    acquired = await ctx.redis.set(lock_key, session_id, nx=True, ex=lock_ttl)
    if not acquired:
        return {
            "received": True,
            "dispatched": False,
            "reason": "already_dispatched",
            "roomName": room_name,
        }
    token_ttl = spec.session.maxDurationSeconds + 600
    try:
        await _enforce_org_session_quotas(
            ctx, target_ns, session_id=session_id, reservation_ttl=token_ttl
        )
    except BaseException:
        await ctx.redis.delete(lock_key)
        raise

    target_revision, release_track = _select_release_track(spec)
    try:
        claimed = await ctx.pool.claim_pod(
            namespace=target_ns,
            agent=agent_name,
            spec=spec,
            session_id=session_id,
            target_revision=target_revision,
            release_track=release_track,
        )
    except BaseException as exc:
        with contextlib.suppress(Exception):
            await ctx.redis.delete(lock_key)
        with contextlib.suppress(Exception):
            await release_org_session(ctx.redis, target_ns, session_id)
        if isinstance(exc, PoolSaturatedError):
            await _best_effort_event(
                ctx,
                "pool.saturated_429",
                {
                    "agentName": agent_name,
                    "namespace": target_ns,
                    "maxAgents": spec.scaling.maxAgents,
                },
                namespace=target_ns,
            )
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        if isinstance(exc, ColdStartTimeoutError):
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        raise

    session_created = False
    activation_sent = False

    async def _rollback_sip() -> None:
        # Each step on its own, so a failing delete_session can't skip the pod release.
        if session_created:
            try:
                await ctx.sessions.delete_session(session_id)
            except Exception:
                logger.warning("SIP rollback delete_session failed for %s", session_id)
        try:
            await ctx.redis.delete(
                lock_key,
                runner_access_token_key(session_id),
                client_session_token_key(session_id),
            )
        except Exception:
            logger.warning("SIP rollback key cleanup failed for %s", session_id)
        try:
            await release_org_session(ctx.redis, target_ns, session_id)
        except Exception:
            logger.warning("SIP rollback quota release failed for %s", session_id)
        try:
            await ctx.pool.release_pod(
                session_id=session_id,
                namespace=target_ns,
                agent=agent_name,
                pod_name=claimed.pod_name,
                revision=claimed.revision,
                reuse_policy=ReusePolicy.NEVER if activation_sent else ReusePolicy.COOLDOWN,
                cooldown_seconds=spec.scaling.cooldownSeconds,
            )
        except Exception:
            logger.warning("SIP rollback pod release failed for %s", claimed.pod_name)

    try:
        bot_token = mint_livekit_token(
            api_key=cfg.livekit_api_key,
            api_secret=cfg.livekit_api_secret,
            identity=f"agent-{agent_name}-{session_id[:8]}",
            name=f"{agent_name} (AI)",
            room_name=room_name,
            ttl_seconds=lock_ttl,
            room_create=True,
        )
        internal_base = cfg.gateway_internal_url.rstrip("/")
        callback_url = f"{internal_base}/internal/sessions/{session_id}/complete"
        callback_token = mint_callback_token(
            secret=callback_token_secret(ctx),
            session_id=session_id,
            pod_name=claimed.pod_name,
            ttl_seconds=token_ttl,
        )
        runner_token = new_session_secret()
        client_token = new_session_secret()
        await ctx.redis.set(runner_access_token_key(session_id), runner_token, ex=token_ttl)
        await ctx.redis.set(client_session_token_key(session_id), client_token, ex=token_ttl)
    except BaseException:
        await _rollback_sip()
        raise

    sip_identity = str(participant.get("identity") or "") or None
    call_data = {
        "provider": "livekit_sip",
        "namespace": target_ns,
        "call_id": part_attrs.get("sip.callID") or room.get("sid"),
        "from_number": part_attrs.get("sip.phoneNumber"),
        "to_number": part_attrs.get("sip.trunkPhoneNumber"),
        "sipParticipantIdentity": sip_identity,
    }
    record_audio = bool(spec.observability.autoRecord)
    activate_req = ActivatePodRequest(
        sessionId=session_id,
        agentName=agent_name,
        transport=TransportType.LIVEKIT,
        body={"sipCall": call_data},
        livekitUrl=cfg.livekit_internal_url or cfg.livekit_url,
        livekitToken=bot_token,
        roomName=room_name,
        callData=call_data,
        maxDurationSeconds=spec.session.maxDurationSeconds,
        idleTimeoutSeconds=spec.session.idleTimeoutSeconds,
        gatewayCallbackUrl=callback_url,
        callbackToken=callback_token,
        sessionAccessToken=runner_token,
        captureTranscripts=spec.observability.captureTranscripts,
        captureToolPayloads=spec.observability.captureToolPayloads,
        recordAudio=record_audio,
    )

    session_created = False
    try:
        await ctx.sessions.create_session(
            session_id=session_id,
            agent_name=agent_name,
            namespace=target_ns,
            pod_name=claimed.pod_name,
            revision=claimed.revision,
            transport=TransportType.LIVEKIT.value,
            metadata={
                "claimType": claimed.claim_type,
                "releaseTrack": release_track,
                "roomName": room_name,
                "telephonyProvider": "livekit_sip",
                "sipParticipantIdentity": sip_identity,
                "fromNumber": call_data.get("from_number"),
                "toNumber": call_data.get("to_number"),
                "autoRecord": record_audio,
                "maxDurationSeconds": spec.session.maxDurationSeconds,
                META_CAPTURE_TRANSCRIPTS: spec.observability.captureTranscripts,
                META_CAPTURE_TOOL_PAYLOADS: spec.observability.captureToolPayloads,
            },
        )
        session_created = True
        activation_sent = True
        await _activate_claimed_pod(ctx, claimed, activate_req)
    except BaseException:
        await _rollback_sip()
        raise

    SESSIONS_STARTED.labels(
        agent=agent_name,
        transport=TransportType.LIVEKIT.value,
        claim_type=claimed.claim_type,
    ).inc()
    SESSIONS_ACTIVE.labels(agent=agent_name).inc()
    # The session is live now; a webhook failure must not turn that into a 500.
    await _best_effort_event(
        ctx,
        "session.started",
        {
            "sessionId": session_id,
            "agentName": agent_name,
            "namespace": target_ns,
            "podName": claimed.pod_name,
            "revision": claimed.revision,
            "releaseTrack": release_track,
            "transport": TransportType.LIVEKIT.value,
            "claimType": claimed.claim_type,
            "roomName": room_name,
            "source": "livekit_sip",
        },
        namespace=target_ns,
    )
    return {
        "received": True,
        "dispatched": True,
        "sessionId": session_id,
        "agentName": agent_name,
        "namespace": target_ns,
        "roomName": room_name,
        "podName": claimed.pod_name,
    }


@router.post("/v1/public/webhooks/livekit")
async def public_livekit_webhook(request: Request) -> dict[str, Any]:
    """Public LiveKit SIP inbound webhook receiver (authenticated via LiveKit HS256 JWT)."""
    return await handle_livekit_webhook_request(get_ctx(request), request)


def _extract_sip_item_ns(item: dict[str, object]) -> str | None:
    meta = _parse_json_metadata(item.get("metadata"))
    if meta.get("namespace"):
        return str(meta["namespace"])
    nested = item.get("trunk")
    if isinstance(nested, dict):
        n_meta = _parse_json_metadata(nested.get("metadata"))
        if n_meta.get("namespace"):
            return str(n_meta["namespace"])
    return None


async def _resolve_outbound_sip_trunk_id(
    ctx: GatewayContext,
    lk: Any,
    agent_cfg: dict[str, str],
    namespace: str,
    explicit_trunk_id: str | None,
    *,
    allow_unscoped: bool = False,
) -> str:
    try:
        trunks = await lk.list_sip_outbound_trunks()
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="Could not verify SIP outbound trunk ownership"
        ) from exc

    trunks_by_id: dict[str, str | None] = {}
    for item in trunks:
        if not isinstance(item, dict):
            continue
        tid = item.get("sip_trunk_id")
        if isinstance(tid, str) and tid:
            trunks_by_id[tid] = _extract_sip_item_ns(item)

    candidate = (explicit_trunk_id or "").strip() or (
        agent_cfg.get("LIVEKIT_SIP_OUTBOUND_TRUNK_ID")
        or agent_cfg.get("SIP_OUTBOUND_TRUNK_ID")
        or ""
    ).strip()
    if candidate:
        if candidate not in trunks_by_id:
            if allow_unscoped:
                return candidate
            raise HTTPException(
                status_code=403,
                detail=f"SIP outbound trunk '{candidate}' does not belong to '{namespace}'",
            )
        owner_ns = trunks_by_id[candidate]
        if owner_ns == namespace or (allow_unscoped and owner_ns is None):
            return candidate
        raise HTTPException(
            status_code=403,
            detail=f"SIP outbound trunk '{candidate}' does not belong to '{namespace}'",
        )

    for tid, owner_ns in trunks_by_id.items():
        if owner_ns == namespace or (allow_unscoped and owner_ns is None):
            return tid
    raise HTTPException(
        status_code=400,
        detail=(
            "Outbound LiveKit SIP dialout requires 'sipTrunkId' or a configured SIP outbound trunk"
        ),
    )


async def execute_outbound_dial(
    ctx: GatewayContext,
    request: Request,
    principal: Principal,
    agent_name: str,
    namespace: str,
    req: OutboundDialRequest,
) -> OutboundDialResponse:
    """Initiate an outbound PSTN/SIP call bridged to a VoiceAgent pod."""
    enforce_workload_namespace(namespace)
    await enforce_registered_namespace(ctx, namespace)
    agent = await ctx.k8s.get_agent(agent_name, namespace=namespace)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{agent_name}' not found")

    spec = agent.spec
    allow_unscoped = principal.is_system_admin or "*" in principal.allowed_namespaces
    if req.secretRef and not allow_unscoped and req.secretRef not in spec.secretRefs:
        raise HTTPException(
            status_code=403,
            detail=f"secretRef '{req.secretRef}' is not attached to agent '{agent_name}'",
        )
    agent_cfg = await collect_agent_secret_config(
        ctx, spec, namespace, explicit_secret_ref=req.secretRef
    )

    if req.provider == "livekit_sip":
        lk = await resolve_agent_livekit_provisioner(ctx, agent_name, namespace)
        if lk is None:
            raise HTTPException(status_code=400, detail="LiveKit is not enabled")
        trunk_id = await _resolve_outbound_sip_trunk_id(
            ctx,
            lk,
            agent_cfg,
            namespace,
            req.sipTrunkId,
            allow_unscoped=allow_unscoped,
        )
        start_resp, _ = await _start_agent_session(
            ctx,
            agent_name=agent_name,
            req=StartSessionRequest(
                transport=TransportType.LIVEKIT,
                createLiveKitRoom=True,
                recordSession=req.recordSession,
                body=req.body,
            ),
            namespace=namespace,
        )
        room_name = start_resp.roomName or ""
        part_identity = f"pstn-{start_resp.sessionId[:8]}"
        try:
            sip_part = await lk.create_sip_participant(
                sip_trunk_id=trunk_id,
                sip_call_to=req.toNumber,
                room_name=room_name,
                participant_identity=part_identity,
                participant_name=req.toNumber,
                sip_number=req.fromNumber,
            )
        except Exception as exc:
            sess = await ctx.sessions.get_session(start_resp.sessionId)
            if sess is not None:
                await finish_session(
                    ctx,
                    sess,
                    status="error",
                    exit_reason=f"LiveKit SIP dialout failed: {exc}",
                    stop_runner=True,
                    delete_livekit_room=True,
                )
            raise HTTPException(
                status_code=502, detail=f"LiveKit SIP dialout failed: {exc}"
            ) from exc

        call_id = str(sip_part.get("sip_call_id") or sip_part.get("participant_id") or "") or None
        resolved_identity = str(sip_part.get("participant_identity") or part_identity)
        # The callee's phone is already ringing; a metadata write failure must not turn
        # that into a 500 the client retries (placing a second call).
        try:
            await ctx.sessions.update_session_metadata(
                start_resp.sessionId,
                {
                    "sipParticipantIdentity": resolved_identity,
                    "sipTrunkId": trunk_id,
                    "sipCallId": call_id,
                    "toNumber": req.toNumber,
                    "fromNumber": req.fromNumber,
                    "outbound": True,
                    "telephonyProvider": "livekit_sip",
                },
            )
        except Exception as exc:
            logger.warning(
                "Recording dial-out metadata for %s failed: %s", start_resp.sessionId, exc
            )
        out = OutboundDialResponse(
            sessionId=start_resp.sessionId,
            agentName=agent_name,
            namespace=namespace,
            provider="livekit_sip",
            toNumber=req.toNumber,
            fromNumber=req.fromNumber,
            callId=call_id,
            roomName=room_name,
            status="dialing",
        )

    elif req.provider == "twilio":
        if (
            not spec.transports.websocket.enabled
            or "twilio" not in spec.transports.websocket.telephonyProviders
        ):
            raise HTTPException(
                status_code=403,
                detail=f"Telephony provider 'twilio' is not enabled for '{agent_name}'",
            )
        api_base = (
            (agent_cfg.get("TWILIO_API_BASE_URL") or "https://api.twilio.com").strip().rstrip("/")
        )
        account_sid = (agent_cfg.get("TWILIO_ACCOUNT_SID") or "").strip()
        # Tenant credentials only: VOICEPLANE_TWILIO_AUTH_TOKEN verifies inbound webhook
        # signatures and is never sent to Twilio (paired with a tenant-chosen Account SID it
        # would bill the platform's account).
        auth_token = (agent_cfg.get("TWILIO_AUTH_TOKEN") or "").strip()
        from_num = (
            req.fromNumber
            or agent_cfg.get("TWILIO_FROM_NUMBER")
            or agent_cfg.get("TWILIO_PHONE_NUMBER")
            or ""
        ).strip()
        if not account_sid or not auth_token or not from_num:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Twilio dialout requires TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and "
                    "fromNumber (or TWILIO_FROM_NUMBER)"
                ),
            )
        allow_hosts = ctx.settings.parsed_allowed_internal_hosts()
        if api_base != "https://api.twilio.com":
            try:
                await validate_outbound_url(api_base, allow_internal_hosts=allow_hosts)
            except SSRFBlockedError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Invalid TWILIO_API_BASE_URL: {exc}"
                ) from exc

        pub = ctx.settings.gateway_public_url.rstrip("/")
        wh_tok = mint_session_token(
            secret=ctx.settings.session_token_secret,
            session_id=f"dial-{uuid.uuid4().hex[:12]}",
            agent_name=agent_name,
            namespace=namespace,
            ttl_seconds=300,
            token_type="webhook",
        )
        webhook_url = f"{pub}/v1/public/webhooks/{namespace}/{agent_name}/twilio?token={wh_tok}"
        calls_url = f"{api_base}/2010-04-01/Accounts/{quote(account_sid, safe='')}/Calls.json"
        try:
            async with safe_async_client(allow_hosts, timeout=15.0) as client:
                resp = await client.post(
                    calls_url,
                    auth=(account_sid, auth_token),
                    data={
                        "To": req.toNumber,
                        "From": from_num,
                        "Url": webhook_url,
                        "Method": "POST",
                    },
                )
                resp.raise_for_status()
                tw_data = resp.json()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Twilio outbound call failed: {exc}"
            ) from exc

        out = OutboundDialResponse(
            sessionId=None,
            agentName=agent_name,
            namespace=namespace,
            provider="twilio",
            toNumber=req.toNumber,
            fromNumber=from_num,
            callId=str(tw_data.get("sid") or "") or None,
            status=str(tw_data.get("status") or "dialing"),
        )

    elif req.provider == "telnyx":
        if (
            not spec.transports.websocket.enabled
            or "telnyx" not in spec.transports.websocket.telephonyProviders
        ):
            raise HTTPException(
                status_code=403,
                detail=f"Telephony provider 'telnyx' is not enabled for '{agent_name}'",
            )
        api_key = (agent_cfg.get("TELNYX_API_KEY") or "").strip()
        connection_id = (req.sipTrunkId or agent_cfg.get("TELNYX_CONNECTION_ID") or "").strip()
        from_num = (
            req.fromNumber
            or agent_cfg.get("TELNYX_FROM_NUMBER")
            or agent_cfg.get("TELNYX_PHONE_NUMBER")
            or ""
        ).strip()
        if not api_key or not connection_id or not from_num:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Telnyx dialout requires TELNYX_API_KEY, TELNYX_CONNECTION_ID (or sipTrunkId), "
                    "and fromNumber (or TELNYX_FROM_NUMBER)"
                ),
            )
        api_base = (
            (agent_cfg.get("TELNYX_API_BASE_URL") or "https://api.telnyx.com").strip().rstrip("/")
        )
        allow_hosts = ctx.settings.parsed_allowed_internal_hosts()
        if api_base != "https://api.telnyx.com":
            try:
                await validate_outbound_url(api_base, allow_internal_hosts=allow_hosts)
            except SSRFBlockedError as exc:
                raise HTTPException(
                    status_code=400, detail=f"Invalid TELNYX_API_BASE_URL: {exc}"
                ) from exc

        pub = ctx.settings.gateway_public_url.rstrip("/")
        ws_tok = mint_session_token(
            secret=ctx.settings.session_token_secret,
            session_id=f"tel-{uuid.uuid4().hex[:12]}",
            agent_name=agent_name,
            namespace=namespace,
            ttl_seconds=300,
            token_type=TELEPHONY_WS_TOKEN_TYPE,
        )
        stream_url = (
            f"{http_to_ws(pub)}/ws/telnyx?agent={quote(agent_name, safe='')}"
            f"&namespace={quote(namespace, safe='')}&token={ws_tok}"
        )
        client_state = base64.b64encode(
            json.dumps(
                {"agent": agent_name, "namespace": namespace, **req.body},
                separators=(",", ":"),
            ).encode("utf-8")
        ).decode("ascii")
        try:
            async with safe_async_client(allow_hosts, timeout=15.0) as client:
                resp = await client.post(
                    f"{api_base}/v2/calls",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "connection_id": connection_id,
                        "to": req.toNumber,
                        "from": from_num,
                        "stream_url": stream_url,
                        "stream_track": "inbound_track",
                        "stream_bidirectional_mode": "rtp",
                        "client_state": client_state,
                    },
                )
                resp.raise_for_status()
                tx_body = resp.json()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail=f"Telnyx outbound call failed: {exc}"
            ) from exc

        tx_data = tx_body.get("data") if isinstance(tx_body, dict) else {}
        call_ctrl_id = (tx_data.get("call_control_id") if isinstance(tx_data, dict) else None) or (
            tx_body.get("call_control_id") if isinstance(tx_body, dict) else None
        )
        out = OutboundDialResponse(
            sessionId=None,
            agentName=agent_name,
            namespace=namespace,
            provider="telnyx",
            toNumber=req.toNumber,
            fromNumber=from_num,
            callId=str(call_ctrl_id) if call_ctrl_id else None,
            status="dialing",
        )

    else:
        # Direct SIP (provider == "sip")
        raw_target = req.toNumber.strip()
        if raw_target.lower().startswith(("sip:", "sips:")):
            dialout_uri = raw_target
        elif "@" in raw_target:
            dialout_uri = f"sip:{raw_target}"
        else:
            sip_dom = (
                spec.transports.sip.domain
                or (agent_cfg.get("SIP_DOMAIN") or "").strip()
                or ctx.settings.sip_default_domain
            )
            if not sip_dom:
                raise HTTPException(
                    status_code=400,
                    detail="Direct SIP dialout requires sipDomain on the agent or a full sip: URI",
                )
            dialout_uri = f"sip:{raw_target}@{sip_dom}"

        start_resp, _ = await _start_agent_session(
            ctx,
            agent_name=agent_name,
            req=StartSessionRequest(
                transport=TransportType.SIP,
                recordSession=req.recordSession,
                body=req.body,
            ),
            namespace=namespace,
            trusted_dialout_uri=dialout_uri,
        )
        out = OutboundDialResponse(
            sessionId=start_resp.sessionId,
            agentName=agent_name,
            namespace=namespace,
            provider="sip",
            toNumber=req.toNumber,
            fromNumber=req.fromNumber,
            callId=start_resp.sessionId,
            status="dialing",
        )

    await _best_effort_audit(
        ctx,
        request,
        principal,
        action="session.dialout",
        resource_type="agent",
        resource_id=agent_name,
        details={
            "namespace": namespace,
            "provider": req.provider,
            "toNumber": req.toNumber,
            "sessionId": out.sessionId,
            "callId": out.callId,
        },
    )
    return out


@router.post("/v1/public/{agent_name}/dialout", response_model=OutboundDialResponse)
async def public_dialout(
    agent_name: str,
    req: OutboundDialRequest,
    request: Request,
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    org: str | None = Query(default=None),
    principal: Principal = Depends(_public_principal),
) -> OutboundDialResponse:
    raw_ns = resolve_target_namespace(
        principal, namespace or org, ctx.settings.agents_namespace, action="initiate outbound dial"
    )
    enforce_concrete_namespace(raw_ns, "initiate outbound dial")
    target_ns = await _resolve_org_to_namespace(ctx, raw_ns)
    enforce_namespace_access(principal, target_ns)
    enforce_min_role(principal, "operator")
    enforce_private_credential(principal, "place outbound calls")
    await enforce_rate_limit(
        ctx.redis,
        bucket=f"dialout:{target_ns}:{agent_name}",
        identifier=f"{principal.subject}:{client_ip(request)}",
        limit_per_minute=ctx.settings.rate_limit_start_rpm,
    )
    return await execute_outbound_dial(ctx, request, principal, agent_name, target_ns, req)


async def execute_session_transfer(
    ctx: GatewayContext,
    request: Request,
    principal: Principal | None,
    session: SessionRecordResponse,
    req: SessionTransferRequest,
) -> SessionTransferResponse:
    """Execute a cold (SIP REFER) or warm (3-way consult) call transfer on an active session."""
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Cannot transfer an inactive session")

    meta = session.metadata or {}
    room_name = meta.get("roomName")
    participant_identity = req.participantIdentity or meta.get("sipParticipantIdentity")
    provider_used: str

    if (
        session.transport == TransportType.LIVEKIT.value
        and isinstance(room_name, str)
        and room_name
    ):
        lk = await resolve_agent_livekit_provisioner(ctx, session.agentName, session.namespace)
        if lk is None:
            raise HTTPException(status_code=400, detail="LiveKit is not enabled")

        if req.mode == "warm":
            agent = (
                await ctx.k8s.get_agent(session.agentName, namespace=session.namespace)
                if ctx.k8s.connected
                else None
            )
            agent_cfg = (
                await collect_agent_secret_config(ctx, agent.spec, session.namespace)
                if agent is not None
                else {}
            )
            trunk_id = await _resolve_outbound_sip_trunk_id(
                ctx,
                lk,
                agent_cfg,
                session.namespace,
                str(meta.get("sipTrunkId") or "") or None,
                allow_unscoped=bool(
                    principal and (principal.is_system_admin or "*" in principal.allowed_namespaces)
                ),
            )
            try:
                await lk.create_sip_participant(
                    sip_trunk_id=trunk_id,
                    sip_call_to=req.transferTo,
                    room_name=room_name,
                    participant_identity=f"consult-{secrets.token_hex(4)}",
                    participant_name=f"Transfer ({req.transferTo})",
                    play_dialtone=req.playDialtone,
                    headers=req.headers or None,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"LiveKit warm transfer failed: {exc}"
                ) from exc
        else:
            if not participant_identity:
                try:
                    parts = await lk.list_participants(room_name)
                except Exception:
                    parts = []
                bot_prefix = f"agent-{session.agentName}-"
                for p in parts:
                    if not isinstance(p, dict):
                        continue
                    ident = str(p.get("identity") or "")
                    kind = p.get("kind")
                    if kind in ("SIP", "sip", 3, "PARTICIPANT_KIND_SIP") or (
                        ident and not ident.startswith(bot_prefix)
                    ):
                        participant_identity = ident
                        break
            if not participant_identity:
                raise HTTPException(
                    status_code=400,
                    detail="Could not resolve SIP participantIdentity for cold transfer",
                )
            try:
                await lk.transfer_sip_participant(
                    room_name=room_name,
                    participant_identity=participant_identity,
                    transfer_to=req.transferTo,
                    play_dialtone=req.playDialtone,
                    headers=req.headers or None,
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"LiveKit SIP transfer failed: {exc}"
                ) from exc
        provider_used = "livekit_sip"

    elif session.transport == TransportType.SIP.value:
        claimed = await ctx.pool.get_session_pod(session.sessionId)
        if claimed is None:
            raise HTTPException(status_code=409, detail="Active runner pod not found for session")
        try:
            resp = await post_runner_command(
                ctx,
                claimed.namespace,
                claimed.pod_name,
                claimed.base_url,
                "/transfer",
                {
                    "transferTo": req.transferTo,
                    "mode": req.mode,
                    "headers": req.headers,
                },
            )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502, detail=f"Runner unreachable for transfer: {exc}"
            ) from exc
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502, detail=f"Runner rejected SIP transfer ({resp.status_code})"
            )
        provider_used = "sip"

    else:
        raise HTTPException(
            status_code=400,
            detail="Call transfer is only supported on LiveKit SIP or Direct SIP sessions",
        )

    started_utc = (
        session.startedAt
        if session.startedAt.tzinfo is not None
        else session.startedAt.replace(tzinfo=UTC)
    )
    offset_ms = max(0, int((datetime.now(UTC) - started_utc).total_seconds() * 1000))
    await ctx.sessions.append_session_events(
        session.sessionId,
        [
            SessionEventInput(
                offsetMs=offset_ms,
                category="lifecycle",
                eventType="session.transferred",
                actor="system",
                title=f"Call transferred ({req.mode}) to {req.transferTo}",
                status="ok",
                payload={
                    "transferTo": req.transferTo,
                    "mode": req.mode,
                    "provider": provider_used,
                    "participantIdentity": participant_identity,
                },
            )
        ],
    )
    await _best_effort_audit(
        ctx,
        request,
        principal,
        action="session.transfer",
        resource_type="session",
        resource_id=session.sessionId,
        details={
            "transferTo": req.transferTo,
            "mode": req.mode,
            "provider": provider_used,
            "namespace": session.namespace,
        },
    )
    return SessionTransferResponse(
        sessionId=session.sessionId,
        transferred=True,
        mode=req.mode,
        transferTo=req.transferTo,
        provider=provider_used,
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
    """Session proxy auth: Bearer only -- never the dashboard cookie.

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


@router.post(
    "/v1/public/{agent_name}/sessions/{session_id}/transfer",
    response_model=SessionTransferResponse,
)
async def public_transfer_session(
    agent_name: str,
    session_id: str,
    req: SessionTransferRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> SessionTransferResponse:
    """Transfer an active SIP/PSTN session via API key, operator session, or sessionToken.

    The ``sessionToken`` and public (``pk_``) keys are handed to browsers and client apps, so
    they must not be able to dial arbitrary numbers on the tenant's outbound trunk (toll fraud).
    Those callers may only reach targets in the agent's ``spec.transports.transferAllowlist``
    and may not pick the participant or inject SIP headers. Private keys and signed-in users
    need the ``operator`` role. Every caller is rate limited per session.
    """
    ctx = get_ctx(request)
    principal = await _authenticate_session_proxy(ctx, request, session_id, authorization)
    session = await ctx.sessions.get_session(session_id)
    if session is None or session.agentName != agent_name:
        raise HTTPException(status_code=404, detail="Active session not found")
    if principal is not None:
        enforce_namespace_access(principal, session.namespace)
        enforce_min_role(principal, "operator")
    if principal is None or principal.key_type == "public":
        # Public keys ship inside client apps like the sessionToken does: same allowlist.
        await _enforce_session_token_transfer_policy(ctx, session, req)
    await enforce_rate_limit(
        ctx.redis,
        bucket=f"transfer:{session.namespace}",
        identifier=session.sessionId,
        limit_per_minute=_TRANSFER_RPM_PER_SESSION,
    )
    return await execute_session_transfer(ctx, request, principal, session, req)


# A live call is transferred a handful of times at most; this bounds a stolen token or key.
_TRANSFER_RPM_PER_SESSION = 5


def transfer_target_allowed(target: str, allowlist: list[str]) -> bool:
    """Exact match, or prefix match for entries ending in ``*`` (``+1800*``)."""
    for entry in allowlist:
        entry = entry.strip()
        if not entry:
            continue
        if entry.endswith("*"):
            prefix = entry[:-1]
            if prefix and target.startswith(prefix):
                return True
        elif target == entry:
            return True
    return False


async def _enforce_session_token_transfer_policy(
    ctx: GatewayContext, session: SessionRecordResponse, req: SessionTransferRequest
) -> None:
    if req.headers or req.participantIdentity:
        raise HTTPException(
            status_code=403,
            detail=(
                "sessionToken and public-key callers cannot set transfer headers "
                "or participantIdentity"
            ),
        )
    agent = (
        await ctx.k8s.get_agent(session.agentName, namespace=session.namespace)
        if ctx.k8s.connected
        else None
    )
    allowlist = list(agent.spec.transports.transferAllowlist) if agent is not None else []
    if not transfer_target_allowed(req.transferTo, allowlist):
        raise HTTPException(
            status_code=403,
            detail=(
                "Transfer target is not in the agent's spec.transports.transferAllowlist; "
                "use a private (sk_) API key to transfer to arbitrary destinations"
            ),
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
        enforce_min_role(principal, "operator")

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

    body = await _read_webhook_body_limited(request, 10 * 1024 * 1024)
    forward_headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _STRIPPED_PROXY_HEADERS
    }
    forward_headers.update(await _runner_headers(ctx, session_id))

    try:
        async with runner_client(ctx) as client:
            upstream = await client.request(
                method=request.method,
                url=target_url,
                content=body,
                headers=forward_headers,
                timeout=30.0,
            )
    except httpx.HTTPError as exc:
        logger.warning("Session HTTP proxy failed for %s/%s: %s", agent_name, session_id, exc)
        raise HTTPException(
            status_code=502, detail="Agent runner session proxy request failed"
        ) from exc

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


# One route per method, so each gets its own OpenAPI operation ID.
for _method in ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]:
    router.add_api_route(
        "/v1/public/{agent_name}/sessions/{session_id}/{path:path}",
        proxy_session_http,
        methods=[_method],
    )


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
    jti = str(payload.get("jti") or "")
    if not jti or not await ctx.redis.set(ws_token_used_key(jti), "1", nx=True, ex=300):
        await websocket.close(code=1008, reason="Session token already used or not single-use")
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
    with track_proxied_websocket():
        await _proxy_and_finish_on_connect_failure(
            ctx,
            websocket,
            session_id,
            f"{claimed.ws_base_url}/ws/{session_id}",
            already_counted=True,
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

    # Count accepted telephony WebSockets through handshake and pod cold-start so
    # preStop drain waits for calls still being established, not only already-proxied ones.
    with track_proxied_websocket():
        requested_org = namespace or org
        try:
            resolved_agent, call_data, buffered = await read_telephony_handshake(
                websocket,
                provider=provider,
                query_agent=agent,
                query_namespace=requested_org,
            )
        except TelephonyHandshakeDisconnected:
            logger.info("Telephony %s call hung up during the handshake; not starting it", provider)
            return
        except TimeoutError:
            await websocket.close(code=1008, reason="Timed out waiting for telephony start event")
            return
        except ValueError as exc:
            await websocket.close(code=1009, reason=str(exc))
            return

        if not resolved_agent:
            await websocket.close(
                code=1008, reason="Could not determine target agent from handshake"
            )
            return

        if auth_res.token_deferred:
            deferred_token = _pop_handshake_token(call_data)
            auth_res = (
                await _consume_telephony_token(ctx, deferred_token)
                if deferred_token
                else _TelephonyAuthResult(ok=False)
            )
            if not auth_res.ok:
                await websocket.close(
                    code=1008, reason="A valid single-use telephony token is required"
                )
                return
        else:
            _pop_handshake_token(call_data)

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
        if (
            "*" not in auth_res.allowed_namespaces
            and resolved_ns not in auth_res.allowed_namespaces
        ):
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
            await websocket.close(
                code=1013 if exc.status_code == 429 else 1011, reason=str(exc.detail)
            )
            return

        await _proxy_and_finish_on_connect_failure(
            ctx,
            websocket,
            start_resp.sessionId,
            f"{claimed.ws_base_url}/ws/{start_resp.sessionId}",
            initial_frames=buffered,
            already_counted=True,
        )


async def _proxy_and_finish_on_connect_failure(
    ctx: GatewayContext,
    websocket: WebSocket,
    session_id: str,
    pod_ws_url: str,
    *,
    initial_frames: list[str | bytes] | None = None,
    already_counted: bool = False,
) -> None:
    """Proxy a call to its pod; if the pod side can't be reached, end the session now.

    Without this, a failed pod-side connect left the session ``active`` (counting against
    quota) until the runner's own timeout.
    """
    try:
        await proxy_websocket_to_pod(
            websocket,
            pod_ws_url,
            initial_frames=initial_frames,
            pod_headers=await _runner_headers(ctx, session_id),
            count_active=not already_counted,
        )
    except (OSError, websockets_exceptions.WebSocketException) as exc:
        logger.warning("Pod WebSocket for session %s failed: %s", session_id, exc)
        session = await ctx.sessions.get_session(session_id)
        if session is not None and session.status == "active":
            await finish_session(
                ctx,
                session,
                status="error",
                exit_reason=f"pod_websocket_failed: {type(exc).__name__}",
                stop_runner=True,
            )
        with contextlib.suppress(Exception):
            await websocket.close(code=1011, reason="Agent pod connection failed")


def _pop_handshake_token(call_data: dict[str, Any]) -> str | None:
    """Remove the gateway's ``token`` custom parameter from call data (it never reaches the
    bot) and return it."""
    found: str | None = None
    for field in ("customParameters", "body"):
        params = call_data.get(field)
        if isinstance(params, dict):
            value = params.pop("token", None)
            if isinstance(value, str) and value and found is None:
                found = value
    return found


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

    webhook_tok_payload = (
        verify_session_token(ctx.settings.session_token_secret, token, expected_type="webhook")
        if token
        else None
    )
    if webhook_tok_payload is not None:
        jti = webhook_tok_payload.get("jti")
        if jti and not await ctx.redis.set(f"voiceplane:whtoken:{jti}", "1", nx=True, ex=360):
            raise HTTPException(status_code=401, detail="Webhook token already used")

    twilio_sig_verified = False
    if provider == "twilio" and ctx.settings.twilio_auth_token and webhook_tok_payload is None:
        sig = request.headers.get("x-twilio-signature")
        form_params: list[tuple[str, str]] = []
        ctype = (request.headers.get("content-type") or "").lower()
        if request.method.upper() == "POST" and "application/x-www-form-urlencoded" in ctype:
            raw_body = await _read_webhook_body_limited(request, 256 * 1024)
            form_params = parse_qsl(
                raw_body.decode("utf-8", errors="replace"), keep_blank_values=True
            )
        pub_base = ctx.settings.gateway_public_url.rstrip("/")
        qs = f"?{request.url.query}" if request.url.query else ""
        candidates = [f"{pub_base}{request.url.path}{qs}"]
        if not ctx.settings.production_mode:
            candidates.append(str(request.url))
        if not _verify_twilio_http_signature(
            ctx.settings.twilio_auth_token, candidates, form_params, sig
        ):
            raise HTTPException(status_code=401, detail="Invalid or missing X-Twilio-Signature")
        twilio_sig_verified = True

    principal: Principal | None = None
    has_shared_secret = bool(
        token
        and ctx.settings.telephony_auth_secret
        and constant_time_compare(token, ctx.settings.telephony_auth_secret)
    )
    if not (has_shared_secret or twilio_sig_verified or webhook_tok_payload is not None):
        principal = await authenticate_public(ctx, request, authorization)

    ns = await _resolve_org_to_namespace(ctx, org_or_ns)
    if webhook_tok_payload is not None and (
        webhook_tok_payload.get("ag") != agent_name or webhook_tok_payload.get("ns") != ns
    ):
        raise HTTPException(status_code=403, detail="Webhook token scope mismatch")
    if principal is not None:
        enforce_namespace_access(principal, ns)
        enforce_min_role(principal, "operator")
    elif (has_shared_secret or twilio_sig_verified) and webhook_tok_payload is None:
        static_scope = ctx.settings.parsed_static_key_namespaces()
        if "*" not in static_scope and ns not in static_scope:
            raise HTTPException(
                status_code=403, detail=f"Access denied for organization/namespace '{ns}'"
            )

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
        token_type=TELEPHONY_WS_TOKEN_TYPE,
    )
    body, media_type = build_telephony_webhook_response(
        provider=provider,
        ws_url=ws_url,
        agent_name=agent_name,
        token=ws_token,
        namespace=ns,
    )
    return Response(content=body, media_type=media_type)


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


# One route per method, so each gets its own OpenAPI operation ID.
for _method in ["GET", "POST"]:
    router.add_api_route(
        "/v1/public/webhooks/{org}/{agent_name}/{provider}",
        pcc_telephony_inbound_webhook,
        methods=[_method],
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


# One route per method, so each gets its own OpenAPI operation ID.
for _method in ["GET", "POST"]:
    router.add_api_route(
        "/v1/public/{agent_name}/telephony/{provider}/webhook",
        telephony_inbound_webhook,
        methods=[_method],
    )
