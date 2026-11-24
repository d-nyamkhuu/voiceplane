"""Private Control Plane API (/v1/*): Agents, Pods, Logs, Sessions, Secrets, and Overview."""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pipecat_k8s_common.auth import sign_internal_request
from pipecat_k8s_common.constants import ReusePolicy
from pipecat_k8s_common.models import (
    AgentResponse,
    AgentScaleRequest,
    AgentUpsertRequest,
    ClusterOverviewResponse,
    ImagePullSecretRequest,
    PodSummary,
    SecretSetSummary,
    SecretSetUpsertRequest,
    SessionRecordResponse,
    SipDispatchRuleCreateRequest,
    SipTrunkCreateRequest,
)

from pipecat_k8s_gateway.auth_service import (
    Principal,
    authenticate_private,
    enforce_namespace_access,
    enforce_workload_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_COMPLETED
from pipecat_k8s_gateway.routes.audit import record_audit
from pipecat_k8s_gateway.webhooks import emit_event

logger = logging.getLogger("pipecat_k8s_gateway.routes.private")

router = APIRouter(prefix="/v1")


def _get_ctx(request: Request) -> GatewayContext:
    return request.app.state.ctx


async def _require_private_auth(
    ctx: GatewayContext,
    request: Request,
    authorization: str | None,
    min_role: str = "viewer",
) -> Principal:
    return await authenticate_private(ctx, request, authorization, min_role=min_role)


@router.get("/overview", response_model=ClusterOverviewResponse)
async def cluster_overview(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> ClusterOverviewResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    agents = await ctx.k8s.list_agents(namespace=target_ns) if ctx.k8s.connected else []
    pods = await ctx.k8s.list_pods(namespace=target_ns) if ctx.k8s.connected else []
    active_sessions, total_sessions = await ctx.sessions.count_sessions(namespace=target_ns)

    return ClusterOverviewResponse(
        totalAgents=len(agents),
        totalPods=len(pods),
        warmPods=sum(1 for p in pods if p.state == "warm"),
        activePods=sum(1 for p in pods if p.state == "active"),
        drainingPods=sum(1 for p in pods if p.state == "draining"),
        pendingPods=sum(1 for p in pods if p.state == "pending"),
        activeSessions=active_sessions,
        totalSessions=total_sessions,
        livekitEnabled=ctx.settings.livekit_enabled,
        livekitUrl=ctx.settings.livekit_url if ctx.settings.livekit_enabled else None,
    )


# ---------- Agents ----------


@router.get("/agents", response_model=list[AgentResponse])
async def list_agents(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[AgentResponse]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    return await ctx.k8s.list_agents(namespace=target_ns)


@router.get("/agents/{name}", response_model=AgentResponse)
async def get_agent(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    return agent


_SAFE_RECORDING_PATH_RE = re.compile(r"^[a-zA-Z0-9._/-]{1,180}$")


def _sanitize_recording_filepath(
    namespace: str, session_id: str, room_name: str, audio_only: bool, requested: str | None
) -> str:
    ext = "ogg" if audio_only else "mp4"
    prefix = f"recordings/{namespace}/{session_id}"
    if not requested:
        return f"{prefix}/{room_name}.{ext}"
    cleaned = requested.strip().lstrip("/")
    if (
        ".." in cleaned
        or "\\" in cleaned
        or not _SAFE_RECORDING_PATH_RE.match(cleaned)
    ):
        raise HTTPException(status_code=400, detail="Invalid recording filepath")
    return f"{prefix}/{cleaned}"


@router.post("/agents", response_model=AgentResponse)
async def upsert_agent(
    req: AgentUpsertRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = req.namespace or ctx.settings.agents_namespace
    if target_ns == "*":
        raise HTTPException(
            status_code=400,
            detail="Select a specific organization/namespace to deploy an agent",
        )
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    if req.spec.serviceAccountName and not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail="Specifying a custom serviceAccountName requires 'system_admin' role",
        )
    res = await ctx.k8s.upsert_agent(name=req.name, spec=req.spec, namespace=target_ns)
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.upsert",
        resource_type="agent",
        resource_id=req.name,
        details={"image": req.spec.image, "revision": res.revision, "namespace": target_ns},
    )
    await emit_event(
        ctx,
        "agent.deployed",
        {
            "agentName": req.name,
            "namespace": target_ns,
            "revision": res.revision,
            "image": req.spec.image,
        },
        namespace=target_ns,
    )
    return res


@router.patch("/agents/{name}/scale", response_model=AgentResponse)
async def scale_agent(
    name: str,
    req: AgentScaleRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    if req.minAgents > req.maxAgents:
        raise HTTPException(status_code=400, detail="minAgents cannot exceed maxAgents")
    agent = await ctx.k8s.scale_agent(name, req.minAgents, req.maxAgents, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.scale",
        resource_type="agent",
        resource_id=name,
        details={
            "minAgents": req.minAgents,
            "maxAgents": req.maxAgents,
            "namespace": target_ns,
        },
    )
    return agent


@router.delete("/agents/{name}")
async def delete_agent(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    deleted = await ctx.k8s.delete_agent(name, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.delete",
        resource_type="agent",
        resource_id=name,
        details={"namespace": target_ns},
    )
    return {"deleted": True}


@router.get("/agents/{name}/pods", response_model=list[PodSummary])
async def list_agent_pods(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[PodSummary]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    return await ctx.k8s.list_pods(agent_name=name, namespace=target_ns)


@router.get("/pods", response_model=list[PodSummary])
async def list_all_pods(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[PodSummary]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    return await ctx.k8s.list_pods(namespace=target_ns)


@router.get("/pods/{pod_name}/logs")
async def stream_pod_logs(
    pod_name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    tail: int = Query(default=200, ge=1, le=5000),
    follow: bool = Query(default=False),
    authorization: str | None = Header(default=None),
) -> StreamingResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)

    async def event_stream() -> AsyncIterator[str]:
        async for line in ctx.k8s.stream_pod_logs(
            pod_name, namespace=target_ns, tail_lines=tail, follow=follow
        ):
            yield f"{line}\n"

    return StreamingResponse(event_stream(), media_type="text/plain")


# ---------- Sessions ----------


@router.get("/sessions", response_model=list[SessionRecordResponse])
async def list_sessions(
    request: Request,
    agent: str | None = Query(default=None),
    status: str | None = Query(default=None),
    namespace: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    authorization: str | None = Header(default=None),
) -> list[SessionRecordResponse]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    if namespace:
        enforce_namespace_access(principal, namespace)
    sessions = await ctx.sessions.list_sessions(
        agent_name=agent, status=status, namespace=namespace, limit=limit
    )
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return sessions
    return [s for s in sessions if s.namespace in principal.allowed_namespaces]


@router.get("/sessions/{session_id}", response_model=SessionRecordResponse)
async def get_session(
    session_id: str, request: Request, authorization: str | None = Header(default=None)
) -> SessionRecordResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, session.namespace)
    return session


@router.post("/sessions/{session_id}/stop")
async def stop_session(
    session_id: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, session.namespace)

    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is not None:
        try:
            stop_headers = {}
            if ctx.settings.internal_auth_secret:
                stop_headers = sign_internal_request(
                    ctx.settings.internal_auth_secret, b"", method="POST", path="/stop"
                )
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                await client.post(f"{claimed.base_url}/stop", headers=stop_headers)
        except Exception:
            logger.debug("Best-effort /stop to pod %s failed", claimed.pod_name)

        reuse_policy = ReusePolicy.NEVER
        cooldown_seconds = 300
        if ctx.k8s.connected:
            agent = await ctx.k8s.get_agent(claimed.agent_name, namespace=claimed.namespace)
            if agent is not None:
                reuse_policy = agent.spec.scaling.reusePolicy
                cooldown_seconds = agent.spec.scaling.cooldownSeconds

        await ctx.pool.release_pod(
            session_id=session_id,
            namespace=claimed.namespace,
            agent=claimed.agent_name,
            pod_name=claimed.pod_name,
            revision=claimed.revision,
            reuse_policy=reuse_policy,
            cooldown_seconds=cooldown_seconds,
        )

    room_name = (session.metadata or {}).get("roomName")
    if isinstance(room_name, str) and room_name:
        await ctx.redis.delete(f"pipecat:lkroom:{room_name}")

    if session.status == "active":
        await ctx.sessions.complete_session(
            session_id, status="cancelled", exit_reason="Stopped via Control Plane API"
        )
        SESSIONS_ACTIVE.labels(agent=session.agentName).dec()
        SESSIONS_COMPLETED.labels(agent=session.agentName, status="cancelled").inc()

    await record_audit(
        ctx,
        request,
        principal,
        action="session.stop",
        resource_type="session",
        resource_id=session_id,
        details={"agentName": session.agentName, "namespace": session.namespace},
    )
    return {"stopped": True}


@router.post("/sessions/{session_id}/recording/start")
async def start_session_recording(
    session_id: str,
    request: Request,
    audio_only: bool = Query(default=True),
    filepath: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Opt-in LiveKit Egress recording trigger for an active LiveKit session."""
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled on this cluster")
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, session.namespace)
    room_name = (session.metadata or {}).get("roomName")
    if not room_name or not isinstance(room_name, str):
        raise HTTPException(
            status_code=400, detail="Session has no LiveKit room associated with it"
        )
    safe_filepath = _sanitize_recording_filepath(
        session.namespace, session_id, room_name, audio_only, filepath
    )
    try:
        egress_info = await ctx.livekit.start_room_recording(
            room_name=room_name,
            filepath=safe_filepath,
            audio_only=audio_only,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LiveKit Egress unavailable or rejected recording request: {exc}",
        ) from exc

    egress_id = egress_info.get("egress_id")
    if isinstance(egress_id, str) and egress_id:
        existing_ids = list((session.metadata or {}).get("egressIds") or [])
        if egress_id not in existing_ids:
            existing_ids.append(egress_id)
        await ctx.sessions.update_session_metadata(session_id, {"egressIds": existing_ids})

    await record_audit(
        ctx,
        request,
        principal,
        action="session.recording_start",
        resource_type="session",
        resource_id=session_id,
        details={
            "roomName": room_name,
            "audioOnly": audio_only,
            "egressId": egress_id,
            "namespace": session.namespace,
        },
    )
    return egress_info


@router.post("/sessions/{session_id}/recording/{egress_id}/stop")
async def stop_session_recording(
    session_id: str,
    egress_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    """Stop an in-progress LiveKit Egress recording for a session."""
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled on this cluster")
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, session.namespace)
    known_ids = (session.metadata or {}).get("egressIds")
    if isinstance(known_ids, list) and egress_id not in known_ids:
        raise HTTPException(
            status_code=404,
            detail="Recording egress_id does not belong to this session",
        )
    try:
        egress_info = await ctx.livekit.stop_room_recording(egress_id)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LiveKit Egress failed to stop recording: {exc}",
        ) from exc

    await record_audit(
        ctx,
        request,
        principal,
        action="session.recording_stop",
        resource_type="session",
        resource_id=session_id,
        details={"egressId": egress_id, "namespace": session.namespace},
    )
    return egress_info


# ---------- Cluster-Local Secrets ----------


@router.get("/secrets", response_model=list[SecretSetSummary])
async def list_secrets(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[SecretSetSummary]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_namespace_access(principal, target_ns)
    return await ctx.k8s.list_secrets(namespace=target_ns)


@router.post("/secrets", response_model=SecretSetSummary)
async def upsert_secret(
    req: SecretSetUpsertRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> SecretSetSummary:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    if target_ns == "*":
        raise HTTPException(
            status_code=400,
            detail="Select a specific organization/namespace to write secrets",
        )
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    res = await ctx.k8s.upsert_secret_set(name=req.name, data=req.data, namespace=target_ns)
    await record_audit(
        ctx,
        request,
        principal,
        action="secret.upsert",
        resource_type="secret",
        resource_id=req.name,
        details={"keys": sorted(req.data.keys()), "namespace": target_ns},
    )
    return res


@router.post("/secrets/image-pull", response_model=SecretSetSummary)
async def upsert_image_pull_secret(
    req: ImagePullSecretRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> SecretSetSummary:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    res = await ctx.k8s.upsert_image_pull_secret(
        name=req.name,
        server=req.server,
        username=req.username,
        password=req.password,
        email=req.email,
        namespace=target_ns,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="secret.image_pull_upsert",
        resource_type="secret",
        resource_id=req.name,
        details={"server": req.server, "namespace": target_ns},
    )
    return res


@router.delete("/secrets/{name}")
async def delete_secret(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    deleted = await ctx.k8s.delete_secret(name, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Secret '{name}' not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="secret.delete",
        resource_type="secret",
        resource_id=name,
        details={"namespace": target_ns},
    )
    return {"deleted": True}


# ---------- LiveKit SIP Trunking & Dispatch Rules (Cluster-Global: system_admin) ----------


@router.get("/sip/trunks")
async def list_sip_trunks(
    request: Request, authorization: str | None = Header(default=None)
) -> list[dict[str, object]]:
    ctx = _get_ctx(request)
    await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        return []
    try:
        return await ctx.livekit.list_sip_inbound_trunks()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc


@router.post("/sip/trunks")
async def create_sip_trunk(
    req: SipTrunkCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled")
    try:
        trunk = await ctx.livekit.create_sip_inbound_trunk(
            name=req.name,
            numbers=req.numbers,
            allowed_addresses=req.allowedAddresses,
            auth_username=req.authUsername,
            auth_password=req.authPassword,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP create failed: {exc}") from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.trunk_create",
        resource_type="sip_trunk",
        resource_id=str(trunk.get("sip_trunk_id", req.name)),
        details={"name": req.name, "numbers": req.numbers},
    )
    return trunk


@router.delete("/sip/trunks/{trunk_id}")
async def delete_sip_trunk(
    trunk_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled")
    try:
        res = await ctx.livekit.delete_sip_trunk(trunk_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP delete failed: {exc}") from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.trunk_delete",
        resource_type="sip_trunk",
        resource_id=trunk_id,
    )
    return res


@router.get("/sip/dispatch-rules")
async def list_sip_dispatch_rules(
    request: Request, authorization: str | None = Header(default=None)
) -> list[dict[str, object]]:
    ctx = _get_ctx(request)
    await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        return []
    try:
        return await ctx.livekit.list_sip_dispatch_rules()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc


@router.post("/sip/dispatch-rules")
async def create_sip_dispatch_rule(
    req: SipDispatchRuleCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled")
    try:
        rule = await ctx.livekit.create_sip_dispatch_rule(
            name=req.name,
            room_prefix=req.roomPrefix,
            trunk_ids=req.trunkIds,
            agent_name=req.agentName,
            pin=req.pin,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"LiveKit SIP dispatch rule failed: {exc}"
        ) from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.dispatch_rule_create",
        resource_type="sip_dispatch_rule",
        resource_id=str(rule.get("sip_dispatch_rule_id", req.name)),
        details={"name": req.name, "roomPrefix": req.roomPrefix, "agentName": req.agentName},
    )
    return rule


@router.delete("/sip/dispatch-rules/{rule_id}")
async def delete_sip_dispatch_rule(
    rule_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="system_admin")
    if ctx.livekit is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled")
    try:
        res = await ctx.livekit.delete_sip_dispatch_rule(rule_id)
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"LiveKit SIP dispatch rule delete failed: {exc}"
        ) from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.dispatch_rule_delete",
        resource_type="sip_dispatch_rule",
        resource_id=rule_id,
    )
    return res
