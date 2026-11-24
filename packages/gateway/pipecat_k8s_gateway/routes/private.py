"""Private Control Plane API (/v1/*): Agents, Pods, Logs, Sessions, Secrets, and Overview."""

from __future__ import annotations

import ast
import hashlib
import logging
import re
from collections.abc import AsyncIterator

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pipecat_k8s_common.crd import (
    CanarySpec,
    PipecatAgentSpec,
    build_canary_pod_spec,
    compute_revision,
)
from pipecat_k8s_common.models import (
    AgentCanaryRequest,
    AgentCodeResponse,
    AgentResponse,
    AgentRevisionResponse,
    AgentRollbackRequest,
    AgentScaleRequest,
    AgentUpsertRequest,
    CanaryStatusResponse,
    ClusterOverviewResponse,
    ImagePullSecretRequest,
    PodSummary,
    RevisionMetricsSummary,
    SecretSetSummary,
    SecretSetUpsertRequest,
    SessionRecordResponse,
    SessionTimelineResponse,
    SipDispatchRuleCreateRequest,
    SipTrunkCreateRequest,
)

from pipecat_k8s_gateway.auth_service import (
    Principal,
    authenticate_private,
    enforce_concrete_namespace,
    enforce_namespace_access,
    enforce_registered_namespace,
    enforce_workload_namespace,
    resolve_target_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit
from pipecat_k8s_gateway.session_lifecycle import finish_session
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
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="access this organization"
    )
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
        defaultRunnerImage=ctx.settings.default_runner_image,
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
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="access this organization"
    )
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="inspect a specific agent"
    )
    enforce_concrete_namespace(target_ns, "inspect a specific agent")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = req.namespace or ctx.settings.agents_namespace
    enforce_concrete_namespace(target_ns, "deploy an agent")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    if req.spec.serviceAccountName and not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail="Specifying a custom serviceAccountName requires 'system_admin' role",
        )

    # Org quota check: maxAgents applies when creating a new agent
    quota = await ctx.sessions.get_org_quota(target_ns)
    if quota is not None and quota.max_agents is not None:
        existing_agent = await ctx.k8s.get_agent(req.name, namespace=target_ns)
        if existing_agent is None:
            current_agents = await ctx.k8s.list_agents(namespace=target_ns)
            if len(current_agents) >= quota.max_agents:
                await emit_event(
                    ctx,
                    "quota.exceeded",
                    {
                        "namespace": target_ns,
                        "quota": "maxAgents",
                        "limit": quota.max_agents,
                        "used": len(current_agents),
                    },
                    namespace=target_ns,
                )
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"Organization '{target_ns}' reached its agent quota "
                        f"({len(current_agents)}/{quota.max_agents})"
                    ),
                )

    spec = req.spec.model_copy(deep=True)
    uploaded_code = False

    # M2: the code ConfigMap is always the managed one for this agent, never caller-chosen.
    managed_cm = f"pipecat-code-{req.name}"[:63].rstrip("-")
    canary_cm = f"{f'pipecat-code-{req.name}'[:56].rstrip('-')}-canary"
    if req.botCode is None and not req.clearBotCode and spec.codeConfigMap not in (
        None,
        managed_cm,
    ):
        raise HTTPException(
            status_code=400,
            detail=f"codeConfigMap may only reference the managed ConfigMap '{managed_cm}'",
        )
    if spec.canary and spec.canary.codeConfigMap not in (None, canary_cm):
        raise HTTPException(
            status_code=400,
            detail=f"canary.codeConfigMap may only reference '{canary_cm}'",
        )
    # M1: secretRefs may only name Opaque Secrets (never service-account tokens etc.).
    get_secret_type = getattr(ctx.k8s, "get_secret_type", None)
    if callable(get_secret_type) and getattr(ctx.k8s, "connected", False):
        for ref in [*spec.secretRefs, *spec.imagePullSecrets]:
            sec_type = await get_secret_type(ref, target_ns)
            allowed = (
                {"kubernetes.io/dockerconfigjson"}
                if ref in spec.imagePullSecrets and ref not in spec.secretRefs
                else {"Opaque"}
            )
            if sec_type is not None and sec_type not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Secret '{ref}' has type '{sec_type}', which agents may not mount",
                )
    # H7: never deploy into a namespace whose isolation is not in place.
    ensure_isolation = getattr(ctx.k8s, "ensure_tenant_isolation", None)
    if callable(ensure_isolation):
        try:
            await ensure_isolation(target_ns, ctx.settings)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Tenant isolation for '{target_ns}' could not be verified",
            ) from exc

    if req.botCode is not None:
        sha256 = _validate_bot_code(req.botCode)
        if not spec.image or not spec.image.strip():
            spec.image = ctx.settings.default_runner_image
        if hasattr(ctx.k8s, "upsert_agent_code_configmap"):
            try:
                cm_name = await ctx.k8s.upsert_agent_code_configmap(
                    req.name, req.botCode, namespace=target_ns
                )
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
        else:
            cm_name = f"pipecat-code-{req.name}"[:63].rstrip("-")
        spec.codeConfigMap = cm_name
        spec.codeSha256 = sha256
        uploaded_code = True
    elif req.clearBotCode:
        spec.codeConfigMap = None
        spec.codeSha256 = None

    res = await ctx.k8s.upsert_agent(name=req.name, spec=spec, namespace=target_ns)

    if (
        uploaded_code
        and hasattr(ctx.k8s, "get_agent_uid")
        and hasattr(ctx.k8s, "attach_code_configmap_owner")
    ):
        owner_uid = await ctx.k8s.get_agent_uid(req.name, namespace=target_ns)
        if owner_uid:
            await ctx.k8s.attach_code_configmap_owner(
                req.name, owner_uid=owner_uid, namespace=target_ns
            )
    elif req.clearBotCode and hasattr(ctx.k8s, "delete_agent_code_configmap"):
        await ctx.k8s.delete_agent_code_configmap(req.name, namespace=target_ns)

    # Record immutable revision snapshot (including bot.py source when present)
    stored_bot_code: str | None = req.botCode
    if (
        stored_bot_code is None
        and not req.clearBotCode
        and spec.codeConfigMap
        and hasattr(ctx.k8s, "get_agent_code")
    ):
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


def _managed_code_cm(agent_name: str) -> str:
    return f"pipecat-code-{agent_name}"[:63].rstrip("-")


def _canary_code_cm(agent_name: str) -> str:
    base = f"pipecat-code-{agent_name}"[:56].rstrip("-")
    return f"{base}-canary"


async def _upsert_code_cm(
    ctx: GatewayContext,
    agent_name: str,
    code: str,
    namespace: str,
    *,
    canary: bool = False,
) -> str:
    cm_name = _canary_code_cm(agent_name) if canary else _managed_code_cm(agent_name)
    if hasattr(ctx.k8s, "upsert_agent_code_configmap"):
        try:
            if canary:
                await ctx.k8s.upsert_agent_code_configmap(
                    agent_name, code, namespace=namespace, cm_name_override=cm_name
                )
            else:
                await ctx.k8s.upsert_agent_code_configmap(agent_name, code, namespace=namespace)
        except TypeError:
            await ctx.k8s.upsert_agent_code_configmap(agent_name, code, namespace=namespace)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if hasattr(ctx.k8s, "get_agent_uid") and hasattr(ctx.k8s, "attach_code_configmap_owner"):
            owner_uid = await ctx.k8s.get_agent_uid(agent_name, namespace=namespace)
            if owner_uid:
                try:
                    await ctx.k8s.attach_code_configmap_owner(
                        agent_name,
                        owner_uid=owner_uid,
                        namespace=namespace,
                        cm_name_override=cm_name if canary else None,
                    )
                except TypeError:
                    if not canary:
                        await ctx.k8s.attach_code_configmap_owner(
                            agent_name, owner_uid=owner_uid, namespace=namespace
                        )
    return cm_name


async def _delete_code_cm(
    ctx: GatewayContext, agent_name: str, namespace: str, *, canary: bool = False
) -> None:
    if not hasattr(ctx.k8s, "delete_agent_code_configmap"):
        return
    cm_name = _canary_code_cm(agent_name) if canary else _managed_code_cm(agent_name)
    try:
        if canary:
            await ctx.k8s.delete_agent_code_configmap(
                agent_name, namespace=namespace, cm_name_override=cm_name
            )
        else:
            await ctx.k8s.delete_agent_code_configmap(agent_name, namespace=namespace)
    except TypeError:
        if not canary:
            await ctx.k8s.delete_agent_code_configmap(agent_name, namespace=namespace)


@router.get("/agents/{name}/revisions", response_model=list[AgentRevisionResponse])
async def list_agent_revisions(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    authorization: str | None = Header(default=None),
) -> list[AgentRevisionResponse]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="view agent revisions"
    )
    enforce_concrete_namespace(target_ns, "view agent revisions")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

    rows = await ctx.sessions.list_agent_revisions(target_ns, name, limit=limit)
    current_rev = compute_revision(agent.spec)
    canary_rev = (
        agent.spec.canary.revision
        if agent.spec.canary and agent.spec.canary.weight > 0
        else None
    )
    # Seed an implicit baseline revision entry if the agent pre-dated revision tracking
    if not rows:
        seeded = await ctx.sessions.record_agent_revision(
            namespace=target_ns,
            agent_name=name,
            revision=current_rev,
            spec_dict=agent.spec.model_dump(mode="json", exclude_none=True),
            created_by=None,
            note="Initial revision snapshot",
        )
        rows = [seeded]

    revs = list({r.revision for r in rows})
    metrics_map = await ctx.sessions.compute_revision_metrics(target_ns, name, revisions=revs)
    return [
        r.to_response(
            is_current=(r.revision == current_rev),
            is_canary=(canary_rev is not None and r.revision == canary_rev),
            metrics=metrics_map.get(r.revision, RevisionMetricsSummary()),
        )
        for r in rows
    ]


@router.post("/agents/{name}/rollback", response_model=AgentResponse)
async def rollback_agent(
    name: str,
    req: AgentRollbackRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="rollback an agent"
    )
    enforce_concrete_namespace(target_ns, "rollback an agent")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

    rev_row = await ctx.sessions.get_agent_revision(target_ns, name, req.revision)
    if rev_row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Revision '{req.revision}' not found for agent '{name}'",
        )

    restored_spec = PipecatAgentSpec.model_validate(rev_row.parsed_spec())
    restored_spec.canary = None
    if restored_spec.serviceAccountName and not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail="Rolling back to a spec with custom serviceAccountName requires 'system_admin'",
        )

    if rev_row.bot_code is not None:
        sha256 = _validate_bot_code(rev_row.bot_code)
        cm_name = await _upsert_code_cm(ctx, name, rev_row.bot_code, target_ns, canary=False)
        restored_spec.codeConfigMap = cm_name
        restored_spec.codeSha256 = sha256
    else:
        restored_spec.codeConfigMap = None
        restored_spec.codeSha256 = None
        await _delete_code_cm(ctx, name, target_ns, canary=False)

    await _delete_code_cm(ctx, name, target_ns, canary=True)
    res = await ctx.k8s.upsert_agent(name=name, spec=restored_spec, namespace=target_ns)

    rollback_note = (
        req.note.strip()
        or f"Rolled back to rev #{rev_row.revision_number} ({rev_row.revision})"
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


@router.get("/agents/{name}/canary", response_model=CanaryStatusResponse)
async def get_agent_canary(
    name: str,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> CanaryStatusResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="inspect canary status"
    )
    enforce_concrete_namespace(target_ns, "inspect canary status")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

    stable_rev = compute_revision(agent.spec)
    canary = agent.spec.canary
    active = canary is not None and canary.weight > 0 and canary.revision != stable_rev
    revs = [stable_rev] + ([canary.revision] if canary else [])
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
        canaryMetrics=(
            metrics_map.get(canary.revision, RevisionMetricsSummary())
            if active and canary
            else RevisionMetricsSummary()
        ),
    )


@router.put("/agents/{name}/canary", response_model=AgentResponse)
async def update_agent_canary(
    name: str,
    req: AgentCanaryRequest,
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="configure canary rollout"
    )
    enforce_concrete_namespace(target_ns, "configure canary rollout")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")

    spec = agent.spec.model_copy(deep=True)
    stable_rev = compute_revision(spec)

    # weight == 0 aborts/clears active canary
    if req.weight == 0:
        spec.canary = None
        await _delete_code_cm(ctx, name, target_ns, canary=True)
        res = await ctx.k8s.upsert_agent(name=name, spec=spec, namespace=target_ns)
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
    if req.spec is not None:
        candidate = req.spec.model_copy(deep=True)
        candidate.canary = None
        if candidate.serviceAccountName and not principal.is_system_admin:
            raise HTTPException(
                status_code=403,
                detail="Specifying a custom serviceAccountName requires 'system_admin' role",
            )
        if req.botCode is not None:
            sha256 = _validate_bot_code(req.botCode)
            if not candidate.image or not candidate.image.strip():
                candidate.image = ctx.settings.default_runner_image
            cm_name = await _upsert_code_cm(ctx, name, req.botCode, target_ns, canary=True)
            candidate.codeConfigMap = cm_name
            candidate.codeSha256 = sha256
        canary_rev = compute_revision(candidate)
        if canary_rev == stable_rev:
            raise HTTPException(
                status_code=400,
                detail="Canary spec is identical to the current stable revision",
            )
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
        canary_spec = CanarySpec(
            revision=canary_rev,
            weight=req.weight,
            image=candidate.image,
            imagePullPolicy=candidate.imagePullPolicy,
            imagePullSecrets=list(candidate.imagePullSecrets),
            command=candidate.command,
            args=candidate.args,
            runnerPort=candidate.runnerPort,
            agentProfile=candidate.agentProfile,
            resources=candidate.resources,
            secretRefs=list(candidate.secretRefs),
            env=list(candidate.env),
            codeConfigMap=candidate.codeConfigMap,
            codeSha256=candidate.codeSha256,
            note=req.note,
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
        rev_spec = PipecatAgentSpec.model_validate(rev_row.parsed_spec())
        canary_cm: str | None = None
        canary_sha: str | None = rev_spec.codeSha256
        if rev_row.bot_code is not None:
            canary_sha = _validate_bot_code(rev_row.bot_code)
            canary_cm = await _upsert_code_cm(ctx, name, rev_row.bot_code, target_ns, canary=True)
        else:
            await _delete_code_cm(ctx, name, target_ns, canary=True)
        canary_spec = CanarySpec(
            revision=rev_row.revision,
            weight=req.weight,
            image=rev_spec.image,
            imagePullPolicy=rev_spec.imagePullPolicy,
            imagePullSecrets=list(rev_spec.imagePullSecrets),
            command=rev_spec.command,
            args=rev_spec.args,
            runnerPort=rev_spec.runnerPort,
            agentProfile=rev_spec.agentProfile,
            resources=rev_spec.resources,
            secretRefs=list(rev_spec.secretRefs),
            env=list(rev_spec.env),
            codeConfigMap=canary_cm,
            codeSha256=canary_sha,
            note=req.note or rev_row.note,
        )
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
    res = await ctx.k8s.upsert_agent(name=name, spec=spec, namespace=target_ns)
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
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="promote canary release"
    )
    enforce_concrete_namespace(target_ns, "promote canary release")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    agent = await ctx.k8s.get_agent(name, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
    if agent.spec.canary is None or agent.spec.canary.weight <= 0:
        raise HTTPException(status_code=400, detail=f"No active canary rollout for '{name}'")

    canary_rev = agent.spec.canary.revision
    promoted_spec = build_canary_pod_spec(agent.spec)
    promoted_code: str | None = None

    rev_row = await ctx.sessions.get_agent_revision(target_ns, name, canary_rev)
    if rev_row is not None and rev_row.bot_code is not None:
        promoted_code = rev_row.bot_code
    elif agent.spec.canary.codeConfigMap and hasattr(ctx.k8s, "get_agent_code"):
        try:
            found = await ctx.k8s.get_agent_code(
                name, namespace=target_ns, cm_name_override=_canary_code_cm(name)
            )
            if found is not None:
                promoted_code = found[1]
        except TypeError:
            pass

    if promoted_code is not None:
        sha256 = _validate_bot_code(promoted_code)
        cm_name = await _upsert_code_cm(ctx, name, promoted_code, target_ns, canary=False)
        promoted_spec.codeConfigMap = cm_name
        promoted_spec.codeSha256 = sha256
    else:
        promoted_spec.codeConfigMap = None
        promoted_spec.codeSha256 = None
        await _delete_code_cm(ctx, name, target_ns, canary=False)

    await _delete_code_cm(ctx, name, target_ns, canary=True)
    res = await ctx.k8s.upsert_agent(name=name, spec=promoted_spec, namespace=target_ns)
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
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentCodeResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_concrete_namespace(target_ns, "read agent source code")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    if not hasattr(ctx.k8s, "get_agent_code"):
        raise HTTPException(status_code=404, detail=f"No inline bot.py stored for '{name}'")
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
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> AgentResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = namespace or ctx.settings.agents_namespace
    enforce_concrete_namespace(target_ns, "scale an agent")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    enforce_concrete_namespace(target_ns, "delete an agent")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="access this organization"
    )
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    return await ctx.k8s.list_pods(agent_name=name, namespace=target_ns)


@router.get("/pods", response_model=list[PodSummary])
async def list_all_pods(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[PodSummary]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="access this organization"
    )
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    enforce_concrete_namespace(target_ns, "view pod logs")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)

    # L6: refuse before streaming starts (errors inside a stream can't change the status)
    log_lines = ctx.k8s.stream_pod_logs(
        pod_name, namespace=target_ns, tail_lines=tail, follow=follow
    )
    try:
        first = await log_lines.__anext__()
    except StopAsyncIteration:
        first = None
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    async def event_stream() -> AsyncIterator[str]:
        if first is not None:
            yield f"{first}\n"
            async for line in log_lines:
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
    elif principal.is_system_admin or "*" in principal.allowed_namespaces:
        sessions = await ctx.sessions.list_sessions(
            agent_name=agent, status=status, namespace=None, limit=limit
        )
    else:
        sessions = await ctx.sessions.list_sessions(
            agent_name=agent,
            status=status,
            namespaces=principal.allowed_namespaces,
            limit=limit,
        )
    return sessions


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


@router.get("/sessions/{session_id}/timeline", response_model=SessionTimelineResponse)
async def get_session_timeline(
    session_id: str, request: Request, authorization: str | None = Header(default=None)
) -> SessionTimelineResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    timeline = await ctx.sessions.get_session_timeline(session_id)
    if timeline is None:
        raise HTTPException(status_code=404, detail="Session not found")
    enforce_namespace_access(principal, timeline.session.namespace)
    return timeline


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
    known_ids = (session.metadata or {}).get("egressIds") or []
    if not isinstance(known_ids, list) or egress_id not in known_ids:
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
    include_external: bool = Query(default=False, alias="includeExternal"),
    authorization: str | None = Header(default=None),
) -> list[SecretSetSummary]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = resolve_target_namespace(
        principal, namespace, ctx.settings.agents_namespace, action="list secrets"
    )
    if target_ns != "*":
        enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    if include_external:
        return await ctx.k8s.list_secrets(namespace=target_ns, include_external=True)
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
    enforce_concrete_namespace(target_ns, "write secrets")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    enforce_concrete_namespace(target_ns, "write image pull secrets")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
    enforce_concrete_namespace(target_ns, "delete a secret")
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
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
