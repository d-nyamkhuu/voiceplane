"""Multi-tenant Projects, Signed Event Webhooks, and Session Analytics routes."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pipecat_k8s_common.models import (
    OrgQuotaResponse,
    OrgQuotaUpdateRequest,
    ProjectCreateRequest,
    ProjectResponse,
    SessionAnalyticsResponse,
    WebhookCreatedResponse,
    WebhookCreateRequest,
    WebhookDeliveryResponse,
    WebhookResponse,
)

from pipecat_k8s_gateway.auth_service import (
    authenticate_private,
    enforce_concrete_namespace,
    enforce_namespace_access,
    enforce_registered_namespace,
    enforce_workload_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit
from pipecat_k8s_gateway.ssrf import SSRFBlockedError, validate_outbound_url
from pipecat_k8s_gateway.webhooks import deliver_single_webhook

logger = logging.getLogger("pipecat_k8s_gateway.routes.projects")

router = APIRouter(prefix="/v1", tags=["governance"])


def _get_ctx(request: Request) -> GatewayContext:
    return request.app.state.ctx


# ---------- Multi-Tenant Projects (Namespaces) ----------


@router.get("/projects", response_model=list[ProjectResponse])
async def list_projects(
    request: Request, authorization: str | None = Header(default=None)
) -> list[ProjectResponse]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    projects = await ctx.sessions.list_projects()
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return projects
    return [p for p in projects if p.namespace in principal.allowed_namespaces]


@router.post("/projects", response_model=ProjectResponse)
@router.post("/organizations", response_model=ProjectResponse)
async def create_project(
    req: ProjectCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ProjectResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="system_admin")
    enforce_concrete_namespace(req.namespace, "create an organization")
    enforce_workload_namespace(req.namespace)
    try:
        await ctx.k8s.ensure_namespace(req.namespace)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # H7: the project is only recorded once RBAC, NetworkPolicy and quotas are in place.
    try:
        await ctx.k8s.ensure_tenant_isolation(req.namespace, ctx.settings)
    except Exception as exc:
        logger.exception("Tenant isolation provisioning failed for %s", req.namespace)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not provision isolation for namespace '{req.namespace}' "
                f"({type(exc).__name__}); the organization was not created"
            ),
        ) from exc
    created = await ctx.sessions.create_project(
        name=req.name, namespace=req.namespace, description=req.description
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="organization.create",
        resource_type="organization",
        resource_id=created.namespace,
        details={"name": created.name},
    )
    return created


@router.delete("/projects/{project_id}")
@router.delete("/organizations/{project_id}")
async def delete_project(
    project_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="system_admin")
    deleted = await ctx.sessions.delete_project(project_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Organization not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="organization.delete",
        resource_type="organization",
        resource_id=project_id,
    )
    return {"deleted": True}


# ---------- Signed Outbound Webhooks ----------


@router.get("/webhooks", response_model=list[WebhookResponse])
async def list_webhooks(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[WebhookResponse]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    if namespace:
        enforce_namespace_access(principal, namespace)
    hooks = await ctx.sessions.list_webhooks()
    if namespace and namespace != "*":
        hooks = [h for h in hooks if h.namespace == namespace]
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return hooks
    return [h for h in hooks if h.namespace in principal.allowed_namespaces]


@router.post("/webhooks", response_model=WebhookCreatedResponse)
async def create_webhook(
    req: WebhookCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> WebhookCreatedResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    if req.namespace != "*":
        enforce_workload_namespace(req.namespace)
    enforce_namespace_access(principal, req.namespace)
    try:
        await validate_outbound_url(
            req.url,
            allow_internal_hosts=ctx.settings.parsed_allowed_internal_hosts(),
            resolve_dns=False,
        )
    except SSRFBlockedError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid webhook URL: {exc}") from exc
    created = await ctx.sessions.create_webhook(
        name=req.name,
        url=req.url,
        events=req.events,
        namespace=req.namespace,
        secret=req.secret,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="webhook.create",
        resource_type="webhook",
        resource_id=created.id,
        details={"name": created.name, "events": created.events, "namespace": created.namespace},
    )
    return created


@router.delete("/webhooks/{webhook_id}")
async def delete_webhook(
    webhook_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    hook = await ctx.sessions.get_webhook(webhook_id)
    if hook is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    enforce_namespace_access(principal, hook.namespace)
    deleted = await ctx.sessions.delete_webhook(webhook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Webhook not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="webhook.delete",
        resource_type="webhook",
        resource_id=webhook_id,
    )
    return {"deleted": True}


@router.post("/webhooks/{webhook_id}/test")
async def test_webhook(
    webhook_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    hook = await ctx.sessions.get_webhook(webhook_id)
    if hook is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    enforce_namespace_access(principal, hook.namespace)
    ok, code, err = await deliver_single_webhook(
        ctx=ctx,
        webhook_id=hook.id,
        url=hook.url,
        secret=hook.secret,
        event_type="webhook.test",
        payload={"webhookId": hook.id, "message": "Test delivery from pipecat-kubernetes"},
    )
    return {"success": ok, "statusCode": code, "error": err}


@router.get("/webhooks/{webhook_id}/deliveries", response_model=list[WebhookDeliveryResponse])
async def list_webhook_deliveries(
    webhook_id: str,
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    authorization: str | None = Header(default=None),
) -> list[WebhookDeliveryResponse]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    hook = await ctx.sessions.get_webhook(webhook_id)
    if hook is None:
        raise HTTPException(status_code=404, detail="Webhook not found")
    enforce_namespace_access(principal, hook.namespace)
    return await ctx.sessions.list_webhook_deliveries(webhook_id, limit=limit)


# ---------- Session Latency & Usage Analytics ----------


@router.get("/sessions/analytics", response_model=SessionAnalyticsResponse)
async def session_analytics(
    request: Request,
    namespace: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> SessionAnalyticsResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    if namespace:
        enforce_namespace_access(principal, namespace)
        return await ctx.sessions.compute_session_analytics(namespace=namespace)
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return await ctx.sessions.compute_session_analytics(namespace=None)
    return await ctx.sessions.compute_session_analytics(namespaces=principal.allowed_namespaces)


# ---------- Organization Usage Quotas ----------


async def _build_org_quota_response(
    ctx: GatewayContext, namespace: str, project_name: str | None = None
) -> OrgQuotaResponse:
    quota = await ctx.sessions.get_org_quota(namespace)
    agent_count = 0
    if getattr(ctx.k8s, "connected", False):
        try:
            agent_count = len(await ctx.k8s.list_agents(namespace=namespace))
        except Exception:
            agent_count = 0
    usage = await ctx.sessions.compute_org_usage(namespace, agent_count=agent_count)
    return OrgQuotaResponse(
        namespace=namespace,
        projectName=project_name,
        maxConcurrentSessions=quota.max_concurrent_sessions if quota else None,
        maxMonthlyMinutes=quota.max_monthly_minutes if quota else None,
        maxMonthlySessions=quota.max_monthly_sessions if quota else None,
        maxAgents=quota.max_agents if quota else None,
        usage=usage,
        updatedAt=quota.updated_at if quota else None,
    )


@router.get("/quotas", response_model=list[OrgQuotaResponse])
async def list_org_quotas(
    request: Request,
    authorization: str | None = Header(default=None),
) -> list[OrgQuotaResponse]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    projects = await ctx.sessions.list_projects()
    ns_to_name: dict[str, str | None] = {ctx.settings.agents_namespace: "default"}
    for p in projects:
        ns_to_name[p.namespace] = p.name

    allowed = (
        list(ns_to_name.keys())
        if (principal.is_system_admin or "*" in principal.allowed_namespaces)
        else [ns for ns in ns_to_name if ns in principal.allowed_namespaces]
    )
    results: list[OrgQuotaResponse] = []
    for ns in allowed:
        results.append(await _build_org_quota_response(ctx, ns, ns_to_name.get(ns)))
    return results


@router.get("/quotas/{namespace}", response_model=OrgQuotaResponse)
async def get_org_quota(
    namespace: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> OrgQuotaResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    enforce_concrete_namespace(namespace, "inspect organization quotas")
    enforce_workload_namespace(namespace)
    enforce_namespace_access(principal, namespace)
    await enforce_registered_namespace(ctx, namespace)
    proj = await ctx.sessions.get_project_by_org(namespace)
    proj_name = (
        proj.name if proj else ("default" if namespace == ctx.settings.agents_namespace else None)
    )
    return await _build_org_quota_response(ctx, namespace, proj_name)


@router.put("/quotas/{namespace}", response_model=OrgQuotaResponse)
async def upsert_org_quota(
    namespace: str,
    req: OrgQuotaUpdateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> OrgQuotaResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="system_admin")
    enforce_concrete_namespace(namespace, "update organization quotas")
    enforce_workload_namespace(namespace)
    await enforce_registered_namespace(ctx, namespace)
    await ctx.sessions.upsert_org_quota(
        namespace,
        max_concurrent_sessions=req.maxConcurrentSessions,
        max_monthly_minutes=req.maxMonthlyMinutes,
        max_monthly_sessions=req.maxMonthlySessions,
        max_agents=req.maxAgents,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="org_quota.update",
        resource_type="org_quota",
        resource_id=namespace,
        details=req.model_dump(mode="json"),
    )
    proj = await ctx.sessions.get_project_by_org(namespace)
    proj_name = (
        proj.name if proj else ("default" if namespace == ctx.settings.agents_namespace else None)
    )
    return await _build_org_quota_response(ctx, namespace, proj_name)
