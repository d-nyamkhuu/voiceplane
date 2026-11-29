"""Private Control Plane API (/v1/*): Agents, Pods, Logs, Sessions, Secrets, and Overview."""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from voiceplane_common.constants import (
    canary_code_configmap_name,
    code_configmap_name,
    legacy_canary_code_configmap_name,
)
from voiceplane_common.crd import (
    CanarySpec,
    VoiceAgentSpec,
    build_canary_pod_spec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_common.models import (
    AgentCanaryRequest,
    AgentCodeResponse,
    AgentResponse,
    AgentRestartRequest,
    AgentRevisionResponse,
    AgentRollbackRequest,
    AgentScaleRequest,
    AgentUpsertRequest,
    CanaryStatusResponse,
    ClusterOverviewResponse,
    ImagePullSecretRequest,
    OutboundDialRequest,
    OutboundDialResponse,
    PodSummary,
    RevisionMetricsSummary,
    SecretSetSummary,
    SecretSetUpsertRequest,
    SessionDtmfRequest,
    SessionEventInput,
    SessionRecordingInfoResponse,
    SessionRecordResponse,
    SessionTimelineResponse,
    SessionTransferRequest,
    SessionTransferResponse,
    SipDispatchRuleCreateRequest,
    SipOutboundTrunkCreateRequest,
    SipTrunkCreateRequest,
)

from voiceplane_gateway.agent_spec_guard import enforce_agent_spec_write
from voiceplane_gateway.auth_service import (
    Principal,
    enforce_namespace_access,
    resolve_target_namespace,
)
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import decode_cursor, encode_cursor
from voiceplane_gateway.deps import (
    Ctx,
    ScopedAgent,
    ScopedSession,
    TenantScope,
    enforce_tenant_namespace,
    explicit_concrete_namespace,
    get_agent_or_404,
    get_session_scoped,
    require_livekit,
    require_role,
    resolved_namespace_or_all,
)
from voiceplane_gateway.k8s_client import roll_agents_using_secret
from voiceplane_gateway.recording_storage import (
    RecordingNotFoundError,
    RecordingRangeError,
    normalize_recording_content_type,
    parse_byte_range,
)
from voiceplane_gateway.routes.audit import record_audit
from voiceplane_gateway.routes.public import execute_outbound_dial, execute_session_transfer
from voiceplane_gateway.session_lifecycle import finish_session, post_runner_command
from voiceplane_gateway.timeline_privacy import (
    can_read_call_content,
    redact_timeline_for_viewer,
)
from voiceplane_gateway.transports.livekit import (
    LiveKitProvisioner,
    resolve_agent_livekit_provisioner,
)
from voiceplane_gateway.webhooks import emit_event

logger = logging.getLogger("voiceplane_gateway.routes.private")

router = APIRouter(prefix="/v1")


@router.get("/overview", response_model=ClusterOverviewResponse)
async def cluster_overview(
    ctx: Ctx, scope: TenantScope = Depends(resolved_namespace_or_all("viewer"))
) -> ClusterOverviewResponse:
    target_ns = scope.namespace
    # Every open dashboard tab polls this; one computation per scope per few seconds per
    # replica serves them all instead of full agent/pod LISTs and two COUNT(*)s each.
    cache = ctx.response_cache
    cached = cache.get(("overview", target_ns))
    now = time.monotonic()
    if cached is not None and now - cached[0] < _OVERVIEW_CACHE_SECONDS:
        return cached[1]
    agents = await ctx.k8s.list_agents(namespace=target_ns) if ctx.k8s.connected else []
    pods = await ctx.k8s.list_pods(namespace=target_ns) if ctx.k8s.connected else []
    active_sessions, total_sessions = await ctx.sessions.count_sessions(namespace=target_ns)

    result = ClusterOverviewResponse(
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
        defaultRunnerImage=ctx.settings.default_runner_image,
    )
    if len(cache) > 5_000:
        cache.clear()
    cache[("overview", target_ns)] = (now, result)
    return result


_OVERVIEW_CACHE_SECONDS = 3.0


# ---------- Agents ----------


@router.get("/agents", response_model=list[AgentResponse])
async def list_agents(
    ctx: Ctx, scope: TenantScope = Depends(resolved_namespace_or_all("viewer"))
) -> list[AgentResponse]:
    return await ctx.k8s.list_agents(namespace=scope.namespace)


@router.get("/agents/{name}", response_model=AgentResponse)
async def get_agent(
    name: str,
    scoped: ScopedAgent = Depends(get_agent_or_404("viewer", "inspect a specific agent")),
) -> AgentResponse:
    return scoped.agent


_SAFE_RECORDING_PATH_RE = re.compile(r"^[a-zA-Z0-9._/-]{1,180}$")


def _sanitize_recording_filepath(
    namespace: str, session_id: str, room_name: str, audio_only: bool, requested: str | None
) -> str:
    ext = "ogg" if audio_only else "mp4"
    prefix = f"recordings/{namespace}/{session_id}"
    if not requested:
        return f"{prefix}/{room_name}.{ext}"
    cleaned = requested.strip().lstrip("/")
    if ".." in cleaned or "\\" in cleaned or not _SAFE_RECORDING_PATH_RE.match(cleaned):
        raise HTTPException(status_code=400, detail="Invalid recording filepath")
    return f"{prefix}/{cleaned}"


MAX_BOT_CODE_BYTES = 262_144  # 256 KiB


def _validate_bot_code(code: str) -> str:
    """Validate uploaded bot.py size and Python syntax; return its SHA-256 hex digest."""
    if not code or not code.strip():
        raise HTTPException(status_code=400, detail="botCode must not be empty")
    raw = code.encode("utf-8")
    if len(raw) > MAX_BOT_CODE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"botCode exceeds maximum allowed size of {MAX_BOT_CODE_BYTES // 1024} KiB",
        )
    try:
        ast.parse(code, filename="bot.py")
    except SyntaxError as exc:
        line_info = f" (line {exc.lineno})" if exc.lineno else ""
        raise HTTPException(
            status_code=400,
            detail=f"Invalid Python syntax in bot.py{line_info}: {exc.msg}",
        ) from exc
    return hashlib.sha256(raw).hexdigest()


@router.post("/agents", response_model=AgentResponse)
async def upsert_agent(
    req: AgentUpsertRequest,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(require_role("operator")),
) -> AgentResponse:
    target_ns = req.namespace or ctx.settings.agents_namespace
    await enforce_tenant_namespace(ctx, principal, target_ns, "deploy an agent")
    # H-11: substitute default_runner_image when inline botCode is provided without an image,
    # then validate the materialized spec against strict VoiceAgentSpec.
    spec_data = req.spec.model_dump()
    if req.botCode is not None and not str(spec_data.get("image") or "").strip():
        spec_data["image"] = ctx.settings.default_runner_image
    try:
        spec = VoiceAgentSpec.model_validate(spec_data)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    uploaded_code = False

    # B1: the shared deploy checks (service account, managed ConfigMaps, maxAgents, Secret
    # types on both tracks, tenant isolation) run on the spec as it will be written, before any
    # side effect. Uploaded code always lands in the managed ConfigMap.
    prospective = spec.model_copy(deep=True)
    if req.botCode is not None:
        prospective.codeConfigMap = code_configmap_name(req.name)
    elif req.clearBotCode:
        prospective.codeConfigMap = None
    await enforce_agent_spec_write(ctx, principal, req.name, target_ns, prospective)

    previous_code: str | None = None
    if req.botCode is not None or req.clearBotCode:
        previous_code = await _current_stable_code(ctx, req.name, target_ns)
    if req.botCode is not None:
        sha256 = _validate_bot_code(req.botCode)
        try:
            cm_name = await ctx.k8s.upsert_agent_code_configmap(
                req.name, req.botCode, namespace=target_ns
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        spec.codeConfigMap = cm_name
        spec.codeSha256 = sha256
        uploaded_code = True
    elif req.clearBotCode:
        spec.codeConfigMap = None
        spec.codeSha256 = None

    try:
        res = await ctx.k8s.upsert_agent(
            name=req.name,
            spec=spec,
            namespace=target_ns,
            expected_generation=req.expectedGeneration,
        )
    except BaseException:
        if uploaded_code:
            await _restore_stable_code(ctx, req.name, target_ns, previous_code)
        raise

    if uploaded_code:
        owner_uid = await ctx.k8s.get_agent_uid(req.name, namespace=target_ns)
        if owner_uid:
            await ctx.k8s.attach_code_configmap_owner(
                req.name, owner_uid=owner_uid, namespace=target_ns
            )
    elif req.clearBotCode:
        await ctx.k8s.delete_agent_code_configmap(req.name, namespace=target_ns)

    # Record immutable revision snapshot (including bot.py source when present)
    stored_bot_code: str | None = req.botCode
    if stored_bot_code is None and not req.clearBotCode and spec.codeConfigMap:
        found_code = await ctx.k8s.get_agent_code(req.name, namespace=target_ns)
        if found_code is not None:
            stored_bot_code = found_code[1]
    await ctx.sessions.record_agent_revision(
        namespace=target_ns,
        agent_name=req.name,
        revision=compute_revision(spec),
        spec_dict=spec.model_dump(mode="json", exclude_none=True),
        bot_code=stored_bot_code,
        created_by=principal.email,
        note=req.note,
    )

    await record_audit(
        ctx,
        request,
        principal,
        action="agent.upsert",
        resource_type="agent",
        resource_id=req.name,
        details={
            "image": spec.image,
            "revision": res.revision,
            "namespace": target_ns,
            "codeConfigMap": spec.codeConfigMap,
        },
    )
    await emit_event(
        ctx,
        "agent.deployed",
        {
            "agentName": req.name,
            "namespace": target_ns,
            "revision": res.revision,
            "image": spec.image,
        },
        namespace=target_ns,
    )
    return res


async def _upsert_code_cm(
    ctx: GatewayContext,
    agent_name: str,
    code: str,
    namespace: str,
    *,
    canary: bool = False,
) -> str:
    cm_name = canary_code_configmap_name(agent_name) if canary else code_configmap_name(agent_name)
    override = cm_name if canary else None
    try:
        await ctx.k8s.upsert_agent_code_configmap(
            agent_name, code, namespace=namespace, cm_name_override=override
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    owner_uid = await ctx.k8s.get_agent_uid(agent_name, namespace=namespace)
    if owner_uid:
        await ctx.k8s.attach_code_configmap_owner(
            agent_name, owner_uid=owner_uid, namespace=namespace, cm_name_override=override
        )
    return cm_name


async def _delete_code_cm(
    ctx: GatewayContext, agent_name: str, namespace: str, *, canary: bool = False
) -> None:
    if not canary:
        await ctx.k8s.delete_agent_code_configmap(agent_name, namespace=namespace)
        return
    # Both canary names: a canary started before SPEC-3 uses the legacy one. The delete
    # checks the ConfigMap's agent label, so another agent's code is never removed.
    for cm_name in (
        canary_code_configmap_name(agent_name),
        legacy_canary_code_configmap_name(agent_name),
    ):
        await ctx.k8s.delete_agent_code_configmap(
            agent_name, namespace=namespace, cm_name_override=cm_name
        )


async def _current_stable_code(ctx: GatewayContext, name: str, namespace: str) -> str | None:
    if not ctx.k8s.connected:
        return None
    found = await ctx.k8s.get_agent_code(name, namespace=namespace)
    return found[1] if found is not None else None


async def _restore_stable_code(
    ctx: GatewayContext, name: str, namespace: str, previous: str | None
) -> None:
    """Put the stable bot.py back after a failed CR write (SPEC-2).

    The ConfigMap is written before the VoiceAgent; if the CR write then fails, pods of the old
    revision would otherwise pick up the new code on their next restart.
    """
    try:
        if previous is None:
            await ctx.k8s.delete_agent_code_configmap(name, namespace=namespace)
        else:
            await ctx.k8s.upsert_agent_code_configmap(name, previous, namespace=namespace)
    except Exception:
        logger.warning("Restoring bot code of %s/%s failed", namespace, name, exc_info=True)


async def _write_stable_code(
    ctx: GatewayContext,
    principal: Principal,
    name: str,
    namespace: str,
    spec: VoiceAgentSpec,
    code: str | None,
) -> None:
    """Prepare ``spec`` as the stable track with ``code`` (or none) before upsert.

    B1: the spec is validated as it will be written, then when ``code`` is present the managed
    ConfigMap is written and ``codeConfigMap``/``codeSha256`` set to match. Obsolete ConfigMaps
    (canary, or stable when clearing code) are deleted only *after* ``upsert_agent`` succeeds
    so a conflict or failed CR write never breaks mounts for running pods (M-2).
    """
    spec.codeConfigMap = code_configmap_name(name) if code is not None else None
    await enforce_agent_spec_write(ctx, principal, name, namespace, spec)
    if code is not None:
        sha256 = _validate_bot_code(code)
        spec.codeConfigMap = await _upsert_code_cm(ctx, name, code, namespace, canary=False)
        spec.codeSha256 = sha256
    else:
        spec.codeConfigMap = None
        spec.codeSha256 = None


def _canary_from(
    source: VoiceAgentSpec,
    *,
    revision: str,
    weight: int,
    code_configmap: str | None,
    code_sha256: str | None,
    note: str,
) -> CanarySpec:
    """A canary track running ``source``'s pod template at ``weight`` percent."""
    return CanarySpec(
        revision=revision,
        weight=weight,
        image=source.image,
        imagePullPolicy=source.imagePullPolicy,
        imagePullSecrets=list(source.imagePullSecrets),
        command=source.command,
        args=source.args,
        runnerPort=source.runnerPort,
        agentProfile=source.agentProfile,
        resources=source.resources,
        secretRefs=list(source.secretRefs),
        env=list(source.env),
        codeConfigMap=code_configmap,
        codeSha256=code_sha256,
        note=note,
    )


@router.get("/agents/{name}/revisions", response_model=list[AgentRevisionResponse])
async def list_agent_revisions(
    name: str,
    ctx: Ctx,
    limit: int = Query(default=50, ge=1, le=200),
    scoped: ScopedAgent = Depends(get_agent_or_404("viewer", "view agent revisions")),
) -> list[AgentRevisionResponse]:
    target_ns, agent = scoped.namespace, scoped.agent
    rows = await ctx.sessions.list_agent_revisions(target_ns, name, limit=limit)
    current_rev = compute_revision(agent.spec)
    canary_rev = (
        agent.spec.canary.revision if agent.spec.canary and agent.spec.canary.weight > 0 else None
    )
    revs = list({r.revision for r in rows})
    metrics_map = await ctx.sessions.compute_revision_metrics(target_ns, name, revisions=revs)
    # A rollback re-records an older spec, so the same revision hash can appear more than once.
    # Only the newest entry (rows are newest first) is the live stable/canary one; badging every
    # match showed two "Current Stable" entries in the dashboard.
    current_id = next((r.id for r in rows if r.revision == current_rev), None)
    canary_id = next((r.id for r in rows if canary_rev and r.revision == canary_rev), None)
    return [
        r.to_response(
            is_current=(r.id == current_id),
            is_canary=(r.id == canary_id),
            metrics=metrics_map.get(r.revision, RevisionMetricsSummary()),
        )
        for r in rows
    ]


@router.post("/agents/{name}/rollback", response_model=AgentResponse)
async def rollback_agent(
    name: str,
    req: AgentRollbackRequest,
    request: Request,
    ctx: Ctx,
    scoped: ScopedAgent = Depends(get_agent_or_404("operator", "rollback an agent")),
) -> AgentResponse:
    principal, target_ns = scoped.principal, scoped.namespace
    rev_row = await ctx.sessions.get_agent_revision(target_ns, name, req.revision)
    if rev_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Revision '{req.revision}' not found for agent '{name}'",
        )

    restored_spec = VoiceAgentSpec.model_validate(rev_row.parsed_spec())
    restored_spec.canary = None
    # B1: a stored revision is re-validated against today's rules before it is replayed.
    previous_code = (
        await _current_stable_code(ctx, name, target_ns) if rev_row.bot_code is not None else None
    )
    await _write_stable_code(ctx, principal, name, target_ns, restored_spec, rev_row.bot_code)
    try:
        res = await ctx.k8s.upsert_agent(
            name=name,
            spec=restored_spec,
            namespace=target_ns,
            expected_generation=scoped.agent.generation,
        )
    except BaseException:
        if rev_row.bot_code is not None:
            await _restore_stable_code(ctx, name, target_ns, previous_code)
        raise
    # M-2: delete obsolete ConfigMaps only after the CR write has succeeded.
    if rev_row.bot_code is None:
        await _delete_code_cm(ctx, name, target_ns, canary=False)
    await _delete_code_cm(ctx, name, target_ns, canary=True)

    rollback_note = (
        req.note.strip() or f"Rolled back to rev #{rev_row.revision_number} ({rev_row.revision})"
    )
    await ctx.sessions.record_agent_revision(
        namespace=target_ns,
        agent_name=name,
        revision=compute_revision(restored_spec),
        spec_dict=restored_spec.model_dump(mode="json", exclude_none=True),
        bot_code=rev_row.bot_code,
        created_by=principal.email,
        note=rollback_note,
        is_rollback=True,
    )

    await record_audit(
        ctx,
        request,
        principal,
        action="agent.rollback",
        resource_type="agent",
        resource_id=name,
        details={
            "namespace": target_ns,
            "targetRevision": rev_row.revision,
            "targetRevisionNumber": rev_row.revision_number,
            "newRevision": res.revision,
        },
    )
    await emit_event(
        ctx,
        "agent.rolled_back",
        {
            "agentName": name,
            "namespace": target_ns,
            "revision": res.revision,
            "targetRevision": rev_row.revision,
        },
        namespace=target_ns,
    )
    return res


def _merge_revision_metrics(items: list[RevisionMetricsSummary]) -> RevisionMetricsSummary:
    """Combine metrics across the declared and effective pod revisions of one canary (M-12)."""
    if not items:
        return RevisionMetricsSummary()
    if len(items) == 1:
        return items[0]
    total = sum(m.totalSessions for m in items)
    active = sum(m.activeSessions for m in items)
    completed = sum(m.completedSessions for m in items)
    errors = sum(m.errorSessions for m in items)
    finished = completed + errors
    err_rate = round((errors / finished) * 100.0, 2) if finished > 0 else 0.0
    dur_weight_sum = 0
    dur_weighted = 0.0
    for m in items:
        if m.avgDurationMs > 0 and m.totalSessions > 0:
            w = max(m.totalSessions - m.activeSessions, 1)
            dur_weight_sum += w
            dur_weighted += m.avgDurationMs * w
    avg_dur = round(dur_weighted / dur_weight_sum, 1) if dur_weight_sum > 0 else 0.0
    ttfb_weight_sum = 0
    ttfb_weighted = 0.0
    for m in items:
        if m.avgTtfbMs is not None and m.totalSessions > 0:
            ttfb_weight_sum += m.totalSessions
            ttfb_weighted += m.avgTtfbMs * m.totalSessions
    avg_ttfb = round(ttfb_weighted / ttfb_weight_sum, 1) if ttfb_weight_sum > 0 else None
    return RevisionMetricsSummary(
        totalSessions=total,
        activeSessions=active,
        completedSessions=completed,
        errorSessions=errors,
        errorRate=err_rate,
        avgDurationMs=avg_dur,
        avgTtfbMs=avg_ttfb,
    )


@router.get("/agents/{name}/canary", response_model=CanaryStatusResponse)
async def get_agent_canary(
    name: str,
    ctx: Ctx,
    scoped: ScopedAgent = Depends(get_agent_or_404("viewer", "inspect canary status")),
) -> CanaryStatusResponse:
    target_ns, agent = scoped.namespace, scoped.agent
    stable_rev = compute_revision(agent.spec)
    canary = agent.spec.canary
    effective_canary_rev = compute_canary_revision(agent.spec)
    active = canary is not None and effective_canary_rev is not None
    canary_revs = (
        list(dict.fromkeys([canary.revision, effective_canary_rev]))
        if active and canary is not None and effective_canary_rev is not None
        else []
    )
    revs = list(dict.fromkeys([stable_rev, *canary_revs]))
    metrics_map = await ctx.sessions.compute_revision_metrics(target_ns, name, revisions=revs)

    return CanaryStatusResponse(
        agentName=name,
        namespace=target_ns,
        active=active,
        stableRevision=stable_rev,
        canaryRevision=canary.revision if active and canary else None,
        weight=canary.weight if active and canary else 0,
        canaryImage=canary.image if active and canary else None,
        canaryNote=canary.note if active and canary else "",
        stableMetrics=metrics_map.get(stable_rev, RevisionMetricsSummary()),
        canaryMetrics=_merge_revision_metrics(
            [metrics_map[r] for r in canary_revs if r in metrics_map]
        ),
    )


@router.put("/agents/{name}/canary", response_model=AgentResponse)
async def update_agent_canary(
    name: str,
    req: AgentCanaryRequest,
    request: Request,
    ctx: Ctx,
    scoped: ScopedAgent = Depends(get_agent_or_404("operator", "configure canary rollout")),
) -> AgentResponse:
    principal, target_ns = scoped.principal, scoped.namespace
    spec = scoped.agent.spec.model_copy(deep=True)
    stable_rev = compute_revision(spec)

    # weight == 0 aborts/clears active canary
    if req.weight == 0:
        spec.canary = None
        await enforce_agent_spec_write(ctx, principal, name, target_ns, spec)
        # Field-scoped: only the canary is cleared, on top of the latest stored spec.
        res = await ctx.k8s.upsert_agent(
            name=name,
            namespace=target_ns,
            mutate=lambda latest: latest.model_copy(update={"canary": None}),
        )
        # M-2: delete obsolete canary ConfigMaps only after the CR write has succeeded.
        await _delete_code_cm(ctx, name, target_ns, canary=True)
        await record_audit(
            ctx,
            request,
            principal,
            action="agent.canary_abort",
            resource_type="agent",
            resource_id=name,
            details={"namespace": target_ns, "stableRevision": stable_rev},
        )
        return res

    canary_spec: CanarySpec
    delete_canary_cm_after_upsert = False
    if req.spec is not None:
        # H-11: substitute default_runner_image when inline botCode is provided without an image,
        # then validate against strict VoiceAgentSpec.
        candidate_data = req.spec.model_dump()
        candidate_data["canary"] = None
        if req.botCode is not None and not str(candidate_data.get("image") or "").strip():
            candidate_data["image"] = ctx.settings.default_runner_image
        try:
            candidate = VoiceAgentSpec.model_validate(candidate_data)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if candidate.serviceAccountName and not principal.is_system_admin:
            raise HTTPException(
                status_code=403,
                detail="Specifying a custom serviceAccountName requires 'system_admin' role",
            )
        if req.botCode is not None:
            candidate.codeSha256 = _validate_bot_code(req.botCode)
            candidate.codeConfigMap = canary_code_configmap_name(name)
        canary_rev = compute_revision(candidate)
        if canary_rev == stable_rev:
            raise HTTPException(
                status_code=400,
                detail="Canary spec is identical to the current stable revision",
            )
        canary_spec = _canary_from(
            candidate,
            revision=canary_rev,
            weight=req.weight,
            code_configmap=candidate.codeConfigMap,
            code_sha256=candidate.codeSha256,
            note=req.note,
        )
        await enforce_agent_spec_write(
            ctx, principal, name, target_ns, spec.model_copy(update={"canary": canary_spec})
        )
        if req.botCode is not None:
            await _upsert_code_cm(ctx, name, req.botCode, target_ns, canary=True)
        # Save candidate in revision history so it can be rolled back or inspected later
        await ctx.sessions.record_agent_revision(
            namespace=target_ns,
            agent_name=name,
            revision=canary_rev,
            spec_dict=candidate.model_dump(mode="json", exclude_none=True),
            bot_code=req.botCode,
            created_by=principal.email,
            note=req.note or f"Canary candidate ({req.weight}%)",
        )
    elif req.revision:
        rev_row = await ctx.sessions.get_agent_revision(target_ns, name, req.revision)
        if rev_row is None:
            raise HTTPException(
                status_code=404,
                detail=f"Revision '{req.revision}' not found for agent '{name}'",
            )
        if rev_row.revision == stable_rev:
            raise HTTPException(
                status_code=400,
                detail="Cannot target the current stable revision as canary",
            )
        rev_spec = VoiceAgentSpec.model_validate(rev_row.parsed_spec())
        if rev_spec.serviceAccountName and not principal.is_system_admin:
            raise HTTPException(
                status_code=403,
                detail="Specifying a custom serviceAccountName requires 'system_admin' role",
            )
        has_code = rev_row.bot_code is not None
        canary_spec = _canary_from(
            rev_spec,
            revision=rev_row.revision,
            weight=req.weight,
            code_configmap=canary_code_configmap_name(name) if has_code else None,
            code_sha256=(_validate_bot_code(rev_row.bot_code) if has_code else rev_spec.codeSha256),
            note=req.note or rev_row.note,
        )
        # B1: the stored revision is re-validated before it is replayed as the canary.
        await enforce_agent_spec_write(
            ctx, principal, name, target_ns, spec.model_copy(update={"canary": canary_spec})
        )
        if rev_row.bot_code is not None:
            await _upsert_code_cm(ctx, name, rev_row.bot_code, target_ns, canary=True)
        else:
            delete_canary_cm_after_upsert = True
    elif spec.canary is not None:
        canary_spec = spec.canary.model_copy(
            update={"weight": req.weight, "note": req.note or spec.canary.note}
        )
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide 'revision' or 'spec' when starting a new canary rollout",
        )

    spec.canary = canary_spec
    await enforce_agent_spec_write(ctx, principal, name, target_ns, spec)
    # Field-scoped: a concurrent scale or secret roll is kept, only the canary is replaced.
    res = await ctx.k8s.upsert_agent(
        name=name,
        namespace=target_ns,
        mutate=lambda latest: latest.model_copy(update={"canary": canary_spec}),
    )
    if delete_canary_cm_after_upsert:
        await _delete_code_cm(ctx, name, target_ns, canary=True)
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.canary_update",
        resource_type="agent",
        resource_id=name,
        details={
            "namespace": target_ns,
            "stableRevision": stable_rev,
            "canaryRevision": canary_spec.revision,
            "weight": canary_spec.weight,
        },
    )
    await emit_event(
        ctx,
        "agent.canary_updated",
        {
            "agentName": name,
            "namespace": target_ns,
            "stableRevision": stable_rev,
            "canaryRevision": canary_spec.revision,
            "weight": canary_spec.weight,
        },
        namespace=target_ns,
    )
    return res


@router.post("/agents/{name}/canary/promote", response_model=AgentResponse)
async def promote_agent_canary(
    name: str,
    request: Request,
    ctx: Ctx,
    scoped: ScopedAgent = Depends(get_agent_or_404("operator", "promote canary release")),
) -> AgentResponse:
    principal, target_ns, agent = scoped.principal, scoped.namespace, scoped.agent
    if agent.spec.canary is None or agent.spec.canary.weight <= 0:
        raise HTTPException(status_code=400, detail=f"No active canary rollout for '{name}'")

    canary_rev = agent.spec.canary.revision
    promoted_spec = build_canary_pod_spec(agent.spec)
    promoted_code: str | None = None

    rev_row = await ctx.sessions.get_agent_revision(target_ns, name, canary_rev)
    if rev_row is not None and rev_row.bot_code is not None:
        promoted_code = rev_row.bot_code
    elif agent.spec.canary.codeConfigMap:
        # The name the canary actually references (legacy or current).
        found = await ctx.k8s.get_agent_code(
            name, namespace=target_ns, cm_name_override=agent.spec.canary.codeConfigMap
        )
        if found is not None:
            promoted_code = found[1]

    previous_code = (
        await _current_stable_code(ctx, name, target_ns) if promoted_code is not None else None
    )
    await _write_stable_code(ctx, principal, name, target_ns, promoted_spec, promoted_code)
    try:
        res = await ctx.k8s.upsert_agent(
            name=name,
            spec=promoted_spec,
            namespace=target_ns,
            expected_generation=agent.generation,
        )
    except BaseException:
        if promoted_code is not None:
            await _restore_stable_code(ctx, name, target_ns, previous_code)
        raise
    # M-2: delete obsolete ConfigMaps only after the CR write has succeeded.
    if promoted_code is None:
        await _delete_code_cm(ctx, name, target_ns, canary=False)
    await _delete_code_cm(ctx, name, target_ns, canary=True)
    new_rev = compute_revision(promoted_spec)

    await ctx.sessions.record_agent_revision(
        namespace=target_ns,
        agent_name=name,
        revision=new_rev,
        spec_dict=promoted_spec.model_dump(mode="json", exclude_none=True),
        bot_code=promoted_code,
        created_by=principal.email,
        note=f"Promoted canary {canary_rev} to 100% stable",
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.canary_promote",
        resource_type="agent",
        resource_id=name,
        details={
            "namespace": target_ns,
            "promotedFromCanary": canary_rev,
            "newRevision": new_rev,
        },
    )
    await emit_event(
        ctx,
        "agent.canary_promoted",
        {
            "agentName": name,
            "namespace": target_ns,
            "revision": new_rev,
            "promotedFromCanary": canary_rev,
        },
        namespace=target_ns,
    )
    return res


@router.get("/agents/{name}/code", response_model=AgentCodeResponse)
async def get_agent_code(
    name: str,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "read agent source code")),
) -> AgentCodeResponse:
    target_ns = scope.namespace
    found = await ctx.k8s.get_agent_code(name, namespace=target_ns)
    if found is None:
        raise HTTPException(status_code=404, detail=f"No inline bot.py stored for '{name}'")
    cm_name, code = found
    return AgentCodeResponse(
        agentName=name,
        namespace=target_ns,
        configMap=cm_name,
        code=code,
        sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
    )


@router.patch("/agents/{name}/scale", response_model=AgentResponse)
async def scale_agent(
    name: str,
    req: AgentScaleRequest,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "scale an agent")),
) -> AgentResponse:
    target_ns = scope.namespace
    if req.minAgents > req.maxAgents:
        raise HTTPException(status_code=400, detail="minAgents cannot exceed maxAgents")
    agent = await ctx.k8s.scale_agent(name, req.minAgents, req.maxAgents, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    await record_audit(
        ctx,
        request,
        scope.principal,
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


@router.post("/agents/{name}/restart", response_model=AgentResponse)
async def restart_agent(
    name: str,
    request: Request,
    ctx: Ctx,
    req: AgentRestartRequest | None = Body(default=None),
    scoped: ScopedAgent = Depends(get_agent_or_404("operator", "restart an agent")),
) -> AgentResponse:
    principal, target_ns = scoped.principal, scoped.namespace
    effective_note = (req.note.strip() if req and req.note else "") or "Manual rolling restart"
    spec = scoped.agent.spec.model_copy(deep=True)
    nonce = secrets.token_hex(4)
    spec.rolloutNonce = nonce
    await enforce_agent_spec_write(ctx, principal, name, target_ns, spec)
    res = await ctx.k8s.upsert_agent(
        name=name,
        namespace=target_ns,
        mutate=lambda latest: latest.model_copy(update={"rolloutNonce": nonce}),
    )
    spec = res.spec
    bot_code: str | None = None
    if spec.codeConfigMap:
        found = await ctx.k8s.get_agent_code(name, namespace=target_ns)
        if found is not None:
            bot_code = found[1]
    await ctx.sessions.record_agent_revision(
        namespace=target_ns,
        agent_name=name,
        revision=compute_revision(spec),
        spec_dict=spec.model_dump(mode="json", exclude_none=True),
        bot_code=bot_code,
        created_by=principal.email,
        note=effective_note,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="agent.restart",
        resource_type="agent",
        resource_id=name,
        details={
            "namespace": target_ns,
            "revision": res.revision,
            "rolloutNonce": spec.rolloutNonce,
            "note": effective_note,
        },
    )
    return res


@router.post("/agents/{name}/dialout", response_model=OutboundDialResponse)
async def agent_dialout(
    name: str,
    req: OutboundDialRequest,
    request: Request,
    ctx: Ctx,
    scoped: ScopedAgent = Depends(get_agent_or_404("operator", "initiate an outbound call")),
) -> OutboundDialResponse:
    return await execute_outbound_dial(ctx, request, scoped.principal, name, scoped.namespace, req)


@router.delete("/agents/{name}")
async def delete_agent(
    name: str,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "delete an agent")),
) -> dict[str, bool]:
    target_ns = scope.namespace
    deleted = await ctx.k8s.delete_agent(name, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    # Also explicitly clean up managed code ConfigMaps & revision history
    await _delete_code_cm(ctx, name, target_ns, canary=False)
    await _delete_code_cm(ctx, name, target_ns, canary=True)
    await ctx.sessions.delete_agent_revisions(target_ns, name)
    await record_audit(
        ctx,
        request,
        scope.principal,
        action="agent.delete",
        resource_type="agent",
        resource_id=name,
        details={"namespace": target_ns},
    )
    return {"deleted": True}


@router.get("/agents/{name}/pods", response_model=list[PodSummary])
async def list_agent_pods(
    name: str, ctx: Ctx, scope: TenantScope = Depends(resolved_namespace_or_all("viewer"))
) -> list[PodSummary]:
    return await ctx.k8s.list_pods(agent_name=name, namespace=scope.namespace)


@router.get("/pods", response_model=list[PodSummary])
async def list_all_pods(
    ctx: Ctx, scope: TenantScope = Depends(resolved_namespace_or_all("viewer"))
) -> list[PodSummary]:
    return await ctx.k8s.list_pods(namespace=scope.namespace)


@router.get("/pods/{pod_name}/logs")
async def stream_pod_logs(
    pod_name: str,
    ctx: Ctx,
    tail: int = Query(default=200, ge=1, le=5000),
    follow: bool = Query(default=False),
    scope: TenantScope = Depends(explicit_concrete_namespace("viewer", "view pod logs")),
) -> StreamingResponse:
    # L6: refuse before streaming starts (errors inside a stream can't change the status)
    log_lines = ctx.k8s.stream_pod_logs(
        pod_name, namespace=scope.namespace, tail_lines=tail, follow=follow
    )
    try:
        first = await log_lines.__anext__()
    except StopAsyncIteration:
        first = None
        await log_lines.aclose()
    except PermissionError as exc:
        await log_lines.aclose()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception:
        await log_lines.aclose()
        raise

    async def event_stream() -> AsyncIterator[str]:
        try:
            if first is not None:
                yield f"{first}\n"
                async for line in log_lines:
                    yield f"{line}\n"
        finally:
            await log_lines.aclose()

    return StreamingResponse(event_stream(), media_type="text/plain")


# ---------- Sessions ----------


@router.get("/sessions", response_model=list[SessionRecordResponse])
async def list_sessions(
    response: Response,
    ctx: Ctx,
    agent: str | None = Query(default=None),
    status: str | None = Query(default=None),
    namespace: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    search: str | None = Query(default=None, max_length=128),
    cursor: str | None = Query(
        default=None,
        max_length=256,
        description="Opaque keyset cursor from X-Next-Cursor header of the previous page",
    ),
    before: str | None = Query(
        default=None,
        max_length=200,
        description="Legacy '<startedAtMs>:<sessionId>' cursor of the last row already shown",
    ),
    principal: Principal = Depends(require_role("viewer")),
) -> list[SessionRecordResponse]:
    if cursor:
        try:
            page_before: tuple[datetime, str] | None = decode_cursor(cursor)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif before:
        page_before = _parse_session_cursor(before)
    else:
        page_before = None

    fetch_limit = limit + 1
    query = {"search": (search or "").strip() or None, "before": page_before}
    if namespace:
        enforce_namespace_access(principal, namespace)
        rows = await ctx.sessions.list_sessions(
            agent_name=agent, status=status, namespace=namespace, limit=fetch_limit, **query
        )
    elif principal.is_system_admin or "*" in principal.allowed_namespaces:
        rows = await ctx.sessions.list_sessions(
            agent_name=agent, status=status, namespace=None, limit=fetch_limit, **query
        )
    else:
        rows = await ctx.sessions.list_sessions(
            agent_name=agent,
            status=status,
            namespaces=principal.allowed_namespaces,
            limit=fetch_limit,
            **query,
        )
    has_more = len(rows) > limit
    sessions = rows[:limit]
    if has_more and sessions:
        response.headers["X-Next-Cursor"] = encode_cursor(
            sessions[-1].startedAt, sessions[-1].sessionId
        )
    return sessions


def _parse_session_cursor(raw: str) -> tuple[datetime, str]:
    """Parse the legacy ``<startedAtMs>:<sessionId>`` cursor.

    The cursor is at millisecond precision while rows carry microseconds, so it is widened to
    the end of that millisecond: a sibling started in the same millisecond may be returned
    again (the client de-duplicates) but is never skipped.
    """
    ms_raw, sep, session_id = raw.partition(":")
    if not sep or not session_id or not ms_raw or not (ms_raw.isascii() and ms_raw.isdigit()):
        raise HTTPException(status_code=400, detail="Invalid 'before' cursor")
    try:
        ts = datetime.fromtimestamp(int(ms_raw) / 1000, tz=UTC) + timedelta(microseconds=999)
    except (ValueError, OverflowError, OSError) as exc:
        raise HTTPException(status_code=400, detail="Invalid 'before' cursor") from exc
    return ts, session_id


@router.get("/sessions/{session_id}", response_model=SessionRecordResponse)
async def get_session(
    session_id: str, scoped: ScopedSession = Depends(get_session_scoped("viewer"))
) -> SessionRecordResponse:
    return scoped.session


@router.get("/sessions/{session_id}/timeline", response_model=SessionTimelineResponse)
async def get_session_timeline(
    session_id: str, ctx: Ctx, principal: Principal = Depends(require_role("viewer"))
) -> SessionTimelineResponse:
    timeline = await ctx.sessions.get_session_timeline(session_id)
    if timeline is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, timeline.session.namespace)
    # C1: transcript text and tool payloads are call content; viewers see the timeline shape.
    if not can_read_call_content(principal.role):
        return redact_timeline_for_viewer(timeline)
    return timeline


@router.post("/sessions/{session_id}/stop")
async def stop_session(
    session_id: str,
    request: Request,
    ctx: Ctx,
    scoped: ScopedSession = Depends(get_session_scoped("operator")),
) -> dict[str, bool]:
    session = scoped.session
    if session.status == "active":
        await finish_session(
            ctx,
            session,
            status="cancelled",
            exit_reason="Stopped via Control Plane API",
            stop_runner=True,
            delete_livekit_room=True,
        )

    await record_audit(
        ctx,
        request,
        scoped.principal,
        action="session.stop",
        resource_type="session",
        resource_id=session_id,
        details={"agentName": session.agentName, "namespace": session.namespace},
    )
    return {"stopped": True}


@router.post("/sessions/{session_id}/transfer", response_model=SessionTransferResponse)
async def transfer_session(
    session_id: str,
    req: SessionTransferRequest,
    request: Request,
    ctx: Ctx,
    scoped: ScopedSession = Depends(get_session_scoped("operator")),
) -> SessionTransferResponse:
    return await execute_session_transfer(ctx, request, scoped.principal, scoped.session, req)


@router.post("/sessions/{session_id}/dtmf")
async def send_session_dtmf(
    session_id: str,
    req: SessionDtmfRequest,
    request: Request,
    ctx: Ctx,
    scoped: ScopedSession = Depends(get_session_scoped("operator")),
) -> dict[str, object]:
    session = scoped.session
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Session is not active")
    claimed = await ctx.pool.get_session_pod(session_id)
    if claimed is None:
        raise HTTPException(status_code=409, detail="Active runner pod not found for session")

    try:
        resp = await post_runner_command(
            ctx,
            claimed.namespace,
            claimed.pod_name,
            claimed.base_url,
            "/dtmf",
            {"digits": req.digits},
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Runner unreachable for DTMF: {exc}") from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Runner rejected DTMF ({resp.status_code})")

    started_utc = (
        session.startedAt
        if session.startedAt.tzinfo is not None
        else session.startedAt.replace(tzinfo=UTC)
    )
    offset_ms = max(0, int((datetime.now(UTC) - started_utc).total_seconds() * 1000))
    await ctx.sessions.append_session_events(
        session_id,
        [
            SessionEventInput(
                offsetMs=offset_ms,
                category="dtmf",
                eventType="dtmf.sent",
                actor="system",
                title=f"Sent DTMF: {req.digits}",
                status="ok",
                payload={"digits": req.digits},
            )
        ],
    )
    await record_audit(
        ctx,
        request,
        scoped.principal,
        action="session.dtmf",
        resource_type="session",
        resource_id=session_id,
        details={"digits": req.digits, "namespace": session.namespace},
    )
    return {"sessionId": session_id, "sent": True, "digits": req.digits}


@router.get("/sessions/{session_id}/recording", response_model=SessionRecordingInfoResponse)
async def get_session_recording_info(
    session_id: str,
    ctx: Ctx,
    scoped: ScopedSession = Depends(get_session_scoped("viewer")),
) -> SessionRecordingInfoResponse:
    session = scoped.session
    rec = await ctx.sessions.get_session_recording(session_id, include_blob=False)
    raw_egress = (session.metadata or {}).get("egressIds") or []
    egress_ids = [str(e) for e in raw_egress if e] if isinstance(raw_egress, list) else []
    available = rec is not None and (rec.size_bytes > 0 or bool(rec.storage_uri))
    dur_ms = rec.duration_ms if (rec and rec.duration_ms is not None) else session.durationMs
    return SessionRecordingInfoResponse(
        sessionId=session_id,
        available=available,
        contentType=rec.content_type if rec else None,
        sizeBytes=rec.size_bytes if rec else None,
        durationMs=dur_ms if available else None,
        audioUrl=f"/v1/sessions/{session_id}/recording/audio" if available else None,
        egressIds=egress_ids,
    )


@router.get("/sessions/{session_id}/recording/audio")
async def stream_session_recording_audio(
    session_id: str,
    request: Request,
    ctx: Ctx,
    scoped: ScopedSession = Depends(get_session_scoped("viewer")),
) -> Response:
    if not can_read_call_content(scoped.principal.role):
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions: reading call audio requires 'operator' role",
        )
    rec = await ctx.sessions.get_session_recording(session_id, include_blob=False)
    if rec is None:
        raise HTTPException(status_code=404, detail="Session recording not found")

    media_type = normalize_recording_content_type(rec.content_type) or "application/octet-stream"
    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
    }
    range_hdr = request.headers.get("range")

    if rec.storage_uri and ctx.recordings is not None:
        try:
            stream = await ctx.recordings.open_stream(rec.storage_uri, range_header=range_hdr)
        except RecordingNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Session recording not found") from exc
        except RecordingRangeError as exc:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{exc.total_size}"},
            )
        is_partial = bool(range_hdr and range_hdr.strip().lower().startswith("bytes="))
        headers = {
            **base_headers,
            "Content-Length": str(stream.content_length),
        }
        if is_partial:
            headers["Content-Range"] = f"bytes {stream.start}-{stream.end}/{stream.total_size}"
        return StreamingResponse(
            stream.chunks,
            status_code=206 if is_partial else 200,
            media_type=media_type,
            headers=headers,
        )

    # Backward-compatible read fallback for legacy rows migrated from pre-external-storage DBs.
    rec_with_blob = await ctx.sessions.get_session_recording(session_id, include_blob=True)
    if rec_with_blob is None or rec_with_blob.audio_blob is None:
        raise HTTPException(status_code=404, detail="Session recording not found")

    blob = rec_with_blob.audio_blob
    total = len(blob)
    if range_hdr and range_hdr.strip().lower().startswith("bytes="):
        try:
            start, end = parse_byte_range(range_hdr, total)
        except RecordingRangeError:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{total}"},
            )
        chunk = blob[start : end + 1]
        return Response(
            content=chunk,
            status_code=206,
            media_type=media_type,
            headers={
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(chunk)),
            },
        )

    return Response(
        content=blob,
        status_code=200,
        media_type=media_type,
        headers={**base_headers, "Content-Length": str(total)},
    )


_RECORDING_LIVEKIT = "LiveKit is not enabled on this cluster"


async def _resolve_session_and_livekit(
    ctx: GatewayContext, principal: Principal, session_id: str
) -> tuple[SessionRecordResponse, LiveKitProvisioner]:
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        if ctx.livekit is None:
            raise HTTPException(status_code=400, detail=_RECORDING_LIVEKIT)
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, session.namespace)
    lk = await resolve_agent_livekit_provisioner(ctx, session.agentName, session.namespace)
    if lk is None:
        raise HTTPException(status_code=400, detail=_RECORDING_LIVEKIT)
    return session, lk


@router.post("/sessions/{session_id}/recording/start")
async def start_session_recording(
    session_id: str,
    request: Request,
    ctx: Ctx,
    audio_only: bool = Query(default=True),
    filepath: str | None = Query(default=None),
    principal: Principal = Depends(require_role("operator")),
) -> dict[str, object]:
    """Opt-in LiveKit Egress recording trigger for an active LiveKit session."""
    session, livekit = await _resolve_session_and_livekit(ctx, principal, session_id)
    room_name = (session.metadata or {}).get("roomName")
    if not room_name or not isinstance(room_name, str):
        raise HTTPException(
            status_code=400, detail="Session has no LiveKit room associated with it"
        )
    safe_filepath = _sanitize_recording_filepath(
        session.namespace, session_id, room_name, audio_only, filepath
    )
    try:
        egress_info = await livekit.start_room_recording(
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
    ctx: Ctx,
    principal: Principal = Depends(require_role("operator")),
) -> dict[str, object]:
    """Stop an in-progress LiveKit Egress recording for a session."""
    session, livekit = await _resolve_session_and_livekit(ctx, principal, session_id)
    known_ids = (session.metadata or {}).get("egressIds") or []
    if not isinstance(known_ids, list) or egress_id not in known_ids:
        raise HTTPException(
            status_code=404,
            detail="Recording egress_id does not belong to this session",
        )
    try:
        egress_info = await livekit.stop_room_recording(egress_id)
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
    ctx: Ctx,
    include_external: bool = Query(default=False, alias="includeExternal"),
    scope: TenantScope = Depends(resolved_namespace_or_all("operator", "list secrets")),
) -> list[SecretSetSummary]:
    if include_external:
        return await ctx.k8s.list_secrets(namespace=scope.namespace, include_external=True)
    return await ctx.k8s.list_secrets(namespace=scope.namespace)


@router.post("/secrets", response_model=SecretSetSummary)
async def upsert_secret(
    req: SecretSetUpsertRequest,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "write secrets")),
) -> SecretSetSummary:
    target_ns = scope.namespace
    try:
        res = await ctx.k8s.upsert_secret_set(name=req.name, data=req.data, namespace=target_ns)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    await roll_agents_using_secret(ctx, target_ns, req.name, created_by=scope.principal.email)
    await record_audit(
        ctx,
        request,
        scope.principal,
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
    ctx: Ctx,
    scope: TenantScope = Depends(
        explicit_concrete_namespace("operator", "write image pull secrets")
    ),
) -> SecretSetSummary:
    target_ns = scope.namespace
    try:
        res = await ctx.k8s.upsert_image_pull_secret(
            name=req.name,
            server=req.server,
            username=req.username,
            password=req.password,
            email=req.email,
            namespace=target_ns,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    await record_audit(
        ctx,
        request,
        scope.principal,
        action="secret.image_pull_upsert",
        resource_type="secret",
        resource_id=req.name,
        details={"server": req.server, "namespace": target_ns},
    )
    return res


@router.delete("/secrets/{name}/keys/{key}")
async def delete_secret_key(
    name: str,
    key: str,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "update secrets")),
) -> dict[str, bool]:
    target_ns = scope.namespace
    removed = await ctx.k8s.delete_secret_key(name, key, namespace=target_ns)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Key '{key}' not found in secret '{name}'")
    await roll_agents_using_secret(ctx, target_ns, name, created_by=scope.principal.email)
    await record_audit(
        ctx,
        request,
        scope.principal,
        action="secret.key_delete",
        resource_type="secret",
        resource_id=name,
        details={"key": key, "namespace": target_ns},
    )
    return {"deleted": True}


@router.delete("/secrets/{name}")
async def delete_secret(
    name: str,
    request: Request,
    ctx: Ctx,
    scope: TenantScope = Depends(explicit_concrete_namespace("operator", "delete a secret")),
) -> dict[str, bool]:
    target_ns = scope.namespace
    deleted = await ctx.k8s.delete_secret(name, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Secret '{name}' not found")
    await record_audit(
        ctx,
        request,
        scope.principal,
        action="secret.delete",
        resource_type="secret",
        resource_id=name,
        details={"namespace": target_ns},
    )
    return {"deleted": True}


# ---------- LiveKit SIP Trunking & Dispatch Rules (Tenant-Scoped) ----------

_sip_admin = require_role("admin")
_sip_operator = require_role("operator")
_sip_livekit = require_livekit("LiveKit is not enabled")


def _sip_item_namespace(item: dict[str, object]) -> str | None:
    for raw in (
        item.get("metadata"),
        item.get("trunk", {}).get("metadata") if isinstance(item.get("trunk"), dict) else None,
    ):
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("namespace"):
                    return str(parsed["namespace"])
            except Exception:
                continue
        elif isinstance(raw, dict) and raw.get("namespace"):
            return str(raw["namespace"])
    return None


def _filter_sip_items(
    items: list[dict[str, object]], principal: Principal, namespace: str | None
) -> list[dict[str, object]]:
    if namespace:
        enforce_namespace_access(principal, namespace)
    if namespace and namespace != "*":
        items = [it for it in items if _sip_item_namespace(it) == namespace]
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return items
    return [it for it in items if _sip_item_namespace(it) in principal.allowed_namespaces]


def _enforce_sip_item_delete(
    items: list[dict[str, object]],
    id_key: str,
    target_id: str,
    principal: Principal,
    kind_label: str,
) -> None:
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return
    for it in items:
        if str(it.get(id_key) or "") == target_id:
            item_ns = _sip_item_namespace(it)
            if item_ns and item_ns in principal.allowed_namespaces:
                return
            raise HTTPException(
                status_code=403,
                detail=f"Access denied for {kind_label} '{target_id}'",
            )
    raise HTTPException(status_code=404, detail=f"{kind_label} '{target_id}' not found")


@router.get("/sip/trunks")
async def list_sip_trunks(
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_admin),
) -> list[dict[str, object]]:
    if ctx.livekit is None:
        return []
    try:
        items = await ctx.livekit.list_sip_inbound_trunks()
    except Exception as exc:
        logger.warning("LiveKit list_sip_inbound_trunks failed: %s", exc)
        raise HTTPException(status_code=502, detail="LiveKit SIP service unavailable") from exc
    return _filter_sip_items(items, principal, namespace)


@router.post("/sip/trunks")
async def create_sip_trunk(
    req: SipTrunkCreateRequest,
    request: Request,
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_admin),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    target_ns = resolve_target_namespace(
        principal,
        req.namespace or namespace,
        ctx.settings.agents_namespace,
        action="create a SIP trunk",
    )
    await enforce_tenant_namespace(ctx, principal, target_ns, "create a SIP trunk")
    meta_json = json.dumps({"namespace": target_ns}, separators=(",", ":"))
    try:
        trunk = await livekit.create_sip_inbound_trunk(
            name=req.name,
            numbers=req.numbers,
            allowed_addresses=req.allowedAddresses,
            auth_username=req.authUsername,
            auth_password=req.authPassword,
            metadata=meta_json,
        )
    except Exception as exc:
        logger.warning("LiveKit create_sip_inbound_trunk failed: %s", exc)
        raise HTTPException(status_code=502, detail="LiveKit SIP trunk creation failed") from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.trunk_create",
        resource_type="sip_trunk",
        resource_id=str(trunk.get("sip_trunk_id", req.name)),
        details={"name": req.name, "numbers": req.numbers, "namespace": target_ns},
    )
    return trunk


@router.delete("/sip/trunks/{trunk_id}")
async def delete_sip_trunk(
    trunk_id: str,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_sip_admin),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    if not principal.is_system_admin and "*" not in principal.allowed_namespaces:
        try:
            items = await livekit.list_sip_inbound_trunks()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc
        _enforce_sip_item_delete(items, "sip_trunk_id", trunk_id, principal, "SIP trunk")
    try:
        res = await livekit.delete_sip_trunk(trunk_id)
    except Exception as exc:
        logger.warning("LiveKit SIP delete failed: %s", exc)
        raise HTTPException(status_code=502, detail="LiveKit SIP delete failed") from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.trunk_delete",
        resource_type="sip_trunk",
        resource_id=trunk_id,
    )
    return res


@router.get("/sip/outbound-trunks")
async def list_sip_outbound_trunks(
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_admin),
) -> list[dict[str, object]]:
    if ctx.livekit is None:
        return []
    try:
        items = await ctx.livekit.list_sip_outbound_trunks()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc
    return _filter_sip_items(items, principal, namespace)


@router.post("/sip/outbound-trunks")
async def create_sip_outbound_trunk(
    req: SipOutboundTrunkCreateRequest,
    request: Request,
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_admin),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    target_ns = resolve_target_namespace(
        principal,
        req.namespace or namespace,
        ctx.settings.agents_namespace,
        action="create a SIP outbound trunk",
    )
    await enforce_tenant_namespace(ctx, principal, target_ns, "create a SIP outbound trunk")
    meta_json = json.dumps({"namespace": target_ns}, separators=(",", ":"))
    try:
        trunk = await livekit.create_sip_outbound_trunk(
            name=req.name,
            address=req.address,
            numbers=req.numbers,
            transport=req.transport,
            auth_username=req.authUsername,
            auth_password=req.authPassword,
            metadata=meta_json,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"LiveKit SIP outbound trunk create failed: {exc}"
        ) from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.outbound_trunk_create",
        resource_type="sip_outbound_trunk",
        resource_id=str(trunk.get("sip_trunk_id", req.name)),
        details={
            "name": req.name,
            "address": req.address,
            "numbers": req.numbers,
            "namespace": target_ns,
        },
    )
    return trunk


@router.delete("/sip/outbound-trunks/{trunk_id}")
async def delete_sip_outbound_trunk(
    trunk_id: str,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_sip_admin),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    if not principal.is_system_admin and "*" not in principal.allowed_namespaces:
        try:
            items = await livekit.list_sip_outbound_trunks()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc
        _enforce_sip_item_delete(items, "sip_trunk_id", trunk_id, principal, "SIP outbound trunk")
    try:
        res = await livekit.delete_sip_trunk(trunk_id)
    except Exception as exc:
        logger.warning("LiveKit SIP delete failed: %s", exc)
        raise HTTPException(status_code=502, detail="LiveKit SIP delete failed") from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="sip.outbound_trunk_delete",
        resource_type="sip_outbound_trunk",
        resource_id=trunk_id,
    )
    return res


@router.get("/sip/dispatch-rules")
async def list_sip_dispatch_rules(
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_operator),
) -> list[dict[str, object]]:
    if ctx.livekit is None:
        return []
    try:
        items = await ctx.livekit.list_sip_dispatch_rules()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc
    return _filter_sip_items(items, principal, namespace)


@router.post("/sip/dispatch-rules")
async def create_sip_dispatch_rule(
    req: SipDispatchRuleCreateRequest,
    request: Request,
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_sip_operator),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    target_ns = resolve_target_namespace(
        principal,
        req.namespace or namespace,
        ctx.settings.agents_namespace,
        action="create a SIP dispatch rule",
    )
    await enforce_tenant_namespace(ctx, principal, target_ns, "create a SIP dispatch rule")
    if not principal.is_system_admin and "*" not in principal.allowed_namespaces:
        if not req.trunkIds:
            raise HTTPException(
                status_code=400,
                detail="Tenant SIP dispatch rules must specify at least one owned trunkId",
            )
        try:
            inbound_trunks = await livekit.list_sip_inbound_trunks()
        except Exception as exc:
            raise HTTPException(
                status_code=502, detail="Could not verify SIP inbound trunk ownership"
            ) from exc
        owned_ids = {
            str(item.get("sip_trunk_id"))
            for item in inbound_trunks
            if isinstance(item, dict)
            and item.get("sip_trunk_id")
            and _sip_item_namespace(item) == target_ns
        }
        unauthorized = [tid for tid in req.trunkIds if tid not in owned_ids]
        if unauthorized:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"SIP inbound trunk(s) not owned by '{target_ns}': {', '.join(unauthorized)}"
                ),
            )
    try:
        rule = await livekit.create_sip_dispatch_rule(
            name=req.name,
            room_prefix=req.roomPrefix,
            trunk_ids=req.trunkIds,
            agent_name=req.agentName,
            namespace=target_ns,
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
        details={
            "name": req.name,
            "roomPrefix": req.roomPrefix,
            "agentName": req.agentName,
            "namespace": target_ns,
        },
    )
    return rule


@router.delete("/sip/dispatch-rules/{rule_id}")
async def delete_sip_dispatch_rule(
    rule_id: str,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_sip_operator),
    livekit: LiveKitProvisioner = Depends(_sip_livekit),
) -> dict[str, object]:
    if not principal.is_system_admin and "*" not in principal.allowed_namespaces:
        try:
            items = await livekit.list_sip_dispatch_rules()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"LiveKit SIP unavailable: {exc}") from exc
        _enforce_sip_item_delete(
            items, "sip_dispatch_rule_id", rule_id, principal, "SIP dispatch rule"
        )
    try:
        res = await livekit.delete_sip_dispatch_rule(rule_id)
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
