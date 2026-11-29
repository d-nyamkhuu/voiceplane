"""Multi-tenant Projects, Signed Event Webhooks, and Session Analytics routes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.exc import IntegrityError
from voiceplane_common.models import (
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

from voiceplane_gateway.auth_service import (
    Principal,
    enforce_concrete_namespace,
    enforce_namespace_access,
    enforce_registered_namespace,
    enforce_workload_namespace,
)
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import Cursor, WebhookRow, decode_cursor, encode_cursor
from voiceplane_gateway.deps import Ctx, enforce_tenant_namespace, get_ctx, require_role
from voiceplane_gateway.k8s_client import NamespaceTerminatingError
from voiceplane_gateway.routes.audit import record_audit
from voiceplane_gateway.ssrf import SSRFBlockedError, validate_outbound_url
from voiceplane_gateway.webhooks import deliver_single_webhook

logger = logging.getLogger("voiceplane_gateway.routes.projects")

router = APIRouter(prefix="/v1", tags=["governance"])


_viewer = require_role("viewer")
_operator = require_role("operator")
_system_admin = require_role("system_admin")


@dataclass(frozen=True)
class _ScopedWebhook:
    principal: Principal
    hook: WebhookRow


def _scoped_webhook(
    role_dep: Callable[..., Awaitable[Principal]],
) -> Callable[..., Awaitable[_ScopedWebhook]]:
    """The ``{webhook_id}`` webhook (404 "Webhook not found"), then 403 unless the principal
    may access its namespace."""

    async def scoped_webhook(
        webhook_id: str, request: Request, principal: Principal = Depends(role_dep)
    ) -> _ScopedWebhook:
        hook = await get_ctx(request).sessions.get_webhook(webhook_id)
        if hook is None:
            raise HTTPException(status_code=404, detail="Webhook not found")
        enforce_namespace_access(principal, hook.namespace)
        return _ScopedWebhook(principal, hook)

    return scoped_webhook


_viewer_webhook = _scoped_webhook(_viewer)
_operator_webhook = _scoped_webhook(_operator)

# DB-8: list endpoints are bounded. The response body keeps its list shape; when more rows
# exist, the opaque keyset cursor for the next page is returned in this header and is passed
# back as ``?cursor=``.
NEXT_CURSOR_HEADER = "X-Next-Cursor"
_LIST_MAX = 1000


def _parse_cursor(cursor: str | None) -> Cursor | None:
    if not cursor:
        return None
    try:
        return decode_cursor(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _set_next_cursor(response: Response, rows: list[Any], limit: int, ts_attr: str) -> None:
    if len(rows) >= limit and rows:
        last = rows[-1]
        response.headers[NEXT_CURSOR_HEADER] = encode_cursor(getattr(last, ts_attr), last.id)


def _scoped_namespaces(principal: Principal) -> list[str] | None:
    """None for cluster-wide principals, else the principal's namespaces."""
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return None
    return list(principal.allowed_namespaces)


# ---------- Multi-Tenant Projects (Namespaces) ----------


@router.get("/projects", response_model=list[ProjectResponse])
async def list_projects(
    ctx: Ctx,
    response: Response,
    limit: int = Query(default=_LIST_MAX, ge=1, le=_LIST_MAX),
    cursor: str | None = Query(default=None),
    principal: Principal = Depends(_viewer),
) -> list[ProjectResponse]:
    projects = await ctx.sessions.list_projects(
        namespaces=_scoped_namespaces(principal), limit=limit, after=_parse_cursor(cursor)
    )
    _set_next_cursor(response, projects, limit, "createdAt")
    return projects


@router.post("/projects", response_model=ProjectResponse)
async def create_project(
    req: ProjectCreateRequest,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_system_admin),
) -> ProjectResponse:
    enforce_concrete_namespace(req.namespace, "create an organization")
    enforce_workload_namespace(req.namespace)
    if await ctx.sessions.is_registered_namespace(req.namespace):
        raise HTTPException(
            status_code=409,
            detail=f"Namespace '{req.namespace}' already belongs to an organization",
        )
    if await ctx.sessions.is_registered_project_name(req.name):
        raise HTTPException(
            status_code=409,
            detail=f"Organization name '{req.name}' already exists",
        )
    try:
        created_ns = await ctx.k8s.ensure_namespace(req.namespace)
    except (PermissionError, NamespaceTerminatingError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def _cleanup_new_namespace() -> None:
        if not created_ns:
            return
        try:
            if await ctx.sessions.is_registered_namespace(req.namespace):
                return
            await ctx.k8s.delete_tenant_namespace(
                req.namespace,
                protected={ctx.settings.agents_namespace, ctx.settings.control_plane_namespace},
            )
        except Exception:
            logger.warning(
                "Failed to clean up newly created namespace %s", req.namespace, exc_info=True
            )

    # S3: never adopt a tenant namespace that still holds a previous tenant's agents, provider
    # Secrets or code ConfigMaps. A namespace created just now is empty. For an existing one the
    # gateway first needs its tenant RoleBinding there (the leftover listing is a namespaced
    # read), then refuses on any managed object. The gateway's own default agents namespace is
    # platform-owned and may already host agents before it is registered as an organization.
    if not created_ns and req.namespace != ctx.settings.agents_namespace:
        try:
            await ctx.k8s.ensure_tenant_role_bindings(req.namespace, ctx.settings)
            leftovers = await ctx.k8s.list_tenant_leftovers(req.namespace)
        except Exception as exc:
            logger.exception("Could not inspect namespace %s for leftovers", req.namespace)
            raise HTTPException(
                status_code=502,
                detail=(
                    f"Could not check namespace '{req.namespace}' for a previous tenant's data "
                    f"({type(exc).__name__}); the organization was not created"
                ),
            ) from exc
        if leftovers:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Namespace '{req.namespace}' still holds Voiceplane-managed objects "
                    f"({', '.join(sorted(leftovers)[:5])}); clean it up or choose another"
                ),
            )
    # H7: the project is only recorded once RBAC, NetworkPolicy and quotas are in place.
    try:
        await ctx.k8s.ensure_tenant_isolation(req.namespace, ctx.settings)
    except Exception as exc:
        await _cleanup_new_namespace()
        logger.exception("Tenant isolation provisioning failed for %s", req.namespace)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not provision isolation for namespace '{req.namespace}' "
                f"({type(exc).__name__}); the organization was not created"
            ),
        ) from exc
    try:
        created = await ctx.sessions.create_project(
            name=req.name, namespace=req.namespace, description=req.description
        )
    except IntegrityError as exc:
        await _cleanup_new_namespace()
        raise HTTPException(
            status_code=409,
            detail=f"Organization name '{req.name}' or namespace '{req.namespace}' already exists",
        ) from exc
    except BaseException:
        await _cleanup_new_namespace()
        raise
    await record_audit(
        ctx,
        request,
        principal,
        action="organization.create",
        resource_type="organization",
        resource_id=created.namespace,
        details={"name": created.name},
        namespace=created.namespace,
    )
    return created


@router.delete("/projects/{project_id}")
async def delete_project(
    project_id: str,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_system_admin),
) -> dict[str, bool]:
    """Delete an organization and everything it owns (S3), failing closed.

    Agents, managed Secrets/ConfigMaps and recording objects are removed first; only then are
    the DB rows (sessions, timelines, recordings, revisions, webhooks, grants) purged. Any
    cleanup failure aborts with 502 and leaves the organization in place so it can be retried,
    instead of orphaning running agents or letting a future project inherit the data.
    """
    proj = await ctx.sessions.get_project(project_id)
    if proj is None:
        raise HTTPException(status_code=404, detail="Organization not found")
    if not ctx.k8s.connected:
        raise HTTPException(
            status_code=503,
            detail="Kubernetes is unavailable; cannot clean up the organization's workloads",
        )
    try:
        await ctx.k8s.decommission_tenant_namespace(proj.namespace)
    except Exception as exc:
        logger.exception("Workload cleanup failed when deleting project %s", project_id)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not remove the organization's agents and secrets "
                f"({type(exc).__name__}); nothing was deleted from the database"
            ),
        ) from exc
    uris = await ctx.sessions.list_namespace_recording_uris(proj.namespace)
    if uris and ctx.recordings is None:
        raise HTTPException(
            status_code=503,
            detail="Recording storage is not configured; cannot delete stored recordings",
        )
    for uri in uris:
        try:
            await ctx.recordings.delete(uri)  # type: ignore[union-attr]
        except Exception as exc:
            logger.exception("Failed to delete recording %s for project %s", uri, project_id)
            raise HTTPException(
                status_code=502,
                detail=f"Could not delete stored recordings ({type(exc).__name__}); retry",
            ) from exc
    # A namespace the gateway created goes with the organization; an adopted or platform-owned
    # one is kept (already emptied above). Failing here keeps the organization, so it can retry.
    try:
        namespace_deleted = await ctx.k8s.delete_tenant_namespace(
            proj.namespace,
            protected={ctx.settings.agents_namespace, ctx.settings.control_plane_namespace},
        )
    except Exception as exc:
        logger.exception("Namespace deletion failed when deleting project %s", project_id)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not delete namespace '{proj.namespace}' ({type(exc).__name__}); "
                "the organization was kept, retry"
            ),
        ) from exc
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
        details={"namespace": proj.namespace, "namespaceDeleted": namespace_deleted},
        namespace="",  # cluster-level: the tenant's tags were just removed (DB-5)
    )
    return {"deleted": True, "namespaceDeleted": namespace_deleted}


# ---------- Signed Outbound Webhooks ----------


@router.get("/webhooks", response_model=list[WebhookResponse])
async def list_webhooks(
    ctx: Ctx,
    response: Response,
    namespace: str | None = Query(default=None),
    limit: int = Query(default=_LIST_MAX, ge=1, le=_LIST_MAX),
    cursor: str | None = Query(default=None),
    principal: Principal = Depends(_viewer),
) -> list[WebhookResponse]:
    if namespace:
        enforce_namespace_access(principal, namespace)
    scope = _scoped_namespaces(principal)
    if namespace and namespace != "*":
        scope = [namespace] if scope is None or namespace in scope else []
    hooks = await ctx.sessions.list_webhooks(
        namespaces=scope, limit=limit, before=_parse_cursor(cursor)
    )
    _set_next_cursor(response, hooks, limit, "createdAt")
    return hooks


@router.post("/webhooks", response_model=WebhookCreatedResponse)
async def create_webhook(
    req: WebhookCreateRequest,
    request: Request,
    ctx: Ctx,
    principal: Principal = Depends(_operator),
) -> WebhookCreatedResponse:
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
    ctx: Ctx,
    scoped: _ScopedWebhook = Depends(_operator_webhook),
) -> dict[str, bool]:
    deleted = await ctx.sessions.delete_webhook(webhook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Webhook not found")
    await record_audit(
        ctx,
        request,
        scoped.principal,
        action="webhook.delete",
        resource_type="webhook",
        resource_id=webhook_id,
        namespace=scoped.hook.namespace,
    )
    return {"deleted": True}


@router.post("/webhooks/{webhook_id}/test")
async def test_webhook(
    webhook_id: str, ctx: Ctx, scoped: _ScopedWebhook = Depends(_operator_webhook)
) -> dict[str, Any]:
    hook = scoped.hook
    ok, code, err = await deliver_single_webhook(
        ctx=ctx,
        webhook_id=hook.id,
        url=hook.url,
        secret=hook.secret,
        event_type="webhook.test",
        payload={"webhookId": hook.id, "message": "Test delivery from voiceplane"},
        max_attempts=1,
    )
    return {"success": ok, "statusCode": code, "error": err}


@router.get("/webhooks/{webhook_id}/deliveries", response_model=list[WebhookDeliveryResponse])
async def list_webhook_deliveries(
    webhook_id: str,
    ctx: Ctx,
    response: Response,
    limit: int = Query(default=50, ge=1, le=500),
    cursor: str | None = Query(default=None),
    _scoped: _ScopedWebhook = Depends(_viewer_webhook),
) -> list[WebhookDeliveryResponse]:
    rows = await ctx.sessions.list_webhook_deliveries(
        webhook_id, limit=limit, before=_parse_cursor(cursor)
    )
    _set_next_cursor(response, rows, limit, "createdAt")
    return rows


@router.post(
    "/webhooks/{webhook_id}/deliveries/{delivery_id}/retry",
    response_model=WebhookDeliveryResponse,
)
async def retry_webhook_delivery(
    webhook_id: str,
    delivery_id: str,
    request: Request,
    ctx: Ctx,
    scoped: _ScopedWebhook = Depends(_operator_webhook),
) -> WebhookDeliveryResponse:
    """Re-queue a failed delivery (ERR-7).

    The row goes back on the durable queue (due now, with at least one attempt left) and the
    worker delivers it under the normal lease, instead of this request POSTing directly and
    racing a worker that may hold the same row. The response is the queued delivery
    (``success`` stays false until the worker reports). A delivery that already succeeded, or
    one a worker is sending right now, is refused with 409.
    """
    status, updated = await ctx.sessions.requeue_webhook_delivery(
        delivery_id, webhook_id, max_attempts=ctx.settings.webhook_max_attempts
    )
    if status == "not_found" or updated is None:
        raise HTTPException(status_code=404, detail="Webhook delivery not found")
    if status == "delivered":
        raise HTTPException(status_code=409, detail="Webhook delivery already succeeded")
    if status == "in_flight":
        raise HTTPException(status_code=409, detail="Webhook delivery is being sent right now")
    ctx.webhook_wakeup.set()
    await record_audit(
        ctx,
        request,
        scoped.principal,
        action="webhook.delivery_retry",
        resource_type="webhook",
        resource_id=webhook_id,
        details={"deliveryId": delivery_id, "queued": True, "attempts": updated.attempts},
        namespace=scoped.hook.namespace,
    )
    return updated


# ---------- Session Latency & Usage Analytics ----------


@router.get("/sessions/analytics", response_model=SessionAnalyticsResponse)
async def session_analytics(
    ctx: Ctx,
    namespace: str | None = Query(default=None),
    principal: Principal = Depends(_viewer),
) -> SessionAnalyticsResponse:
    if namespace:
        enforce_namespace_access(principal, namespace)
        return await ctx.sessions.compute_session_analytics(namespace=namespace)
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return await ctx.sessions.compute_session_analytics(namespace=None)
    return await ctx.sessions.compute_session_analytics(namespaces=principal.allowed_namespaces)


# ---------- Organization Usage Quotas ----------


_QUOTA_LIST_MAX = 500
# Concurrent Kubernetes agent listings while building a quota page.
_QUOTA_K8S_CONCURRENCY = 8


async def _agent_count(ctx: GatewayContext, namespace: str) -> int:
    if not ctx.k8s.connected:
        return 0
    try:
        return len(await ctx.k8s.list_agents(namespace=namespace))
    except Exception:
        return 0


def _quota_response(
    namespace: str,
    project_name: str | None,
    quota: Any,
    usage: Any,
) -> OrgQuotaResponse:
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


async def _build_org_quota_response(
    ctx: GatewayContext, namespace: str, project_name: str | None = None
) -> OrgQuotaResponse:
    quota = await ctx.sessions.get_org_quota(namespace)
    agent_count = await _agent_count(ctx, namespace)
    usage = await ctx.sessions.compute_org_usage(namespace, agent_count=agent_count)
    return _quota_response(namespace, project_name, quota, usage)


@router.get("/quotas", response_model=list[OrgQuotaResponse])
async def list_org_quotas(
    ctx: Ctx,
    response: Response,
    limit: int = Query(default=_QUOTA_LIST_MAX, ge=1, le=_QUOTA_LIST_MAX),
    cursor: str | None = Query(default=None),
    principal: Principal = Depends(_viewer),
) -> list[OrgQuotaResponse]:
    """Quotas and usage per organization, paged by project (DB-8).

    Usage for the whole page comes from one grouped query set (not 4 queries per org at
    once), and the per-org Kubernetes agent listings run with bounded concurrency. The
    gateway's default namespace is listed first, on the first page.
    """
    scope = _scoped_namespaces(principal)
    after = _parse_cursor(cursor)
    projects = await ctx.sessions.list_projects(namespaces=scope, limit=limit, after=after)
    _set_next_cursor(response, projects, limit, "createdAt")
    ns_to_name: dict[str, str | None] = {}
    default_ns = ctx.settings.agents_namespace
    if after is None and (scope is None or default_ns in scope):
        ns_to_name[default_ns] = "default"
    for p in projects:
        ns_to_name[p.namespace] = p.name
    if not ns_to_name:
        return []

    namespaces = list(ns_to_name)
    quotas = await ctx.sessions.get_org_quotas(namespaces)
    usage = await ctx.sessions.compute_org_usage_many(namespaces)
    sem = asyncio.Semaphore(_QUOTA_K8S_CONCURRENCY)

    async def count(ns: str) -> int:
        async with sem:
            return await _agent_count(ctx, ns)

    counts = await asyncio.gather(*(count(ns) for ns in namespaces))
    return [
        _quota_response(
            ns,
            ns_to_name[ns],
            quotas.get(ns),
            usage[ns].model_copy(update={"agentCount": n}),
        )
        for ns, n in zip(namespaces, counts, strict=True)
    ]


@router.get("/quotas/{namespace}", response_model=OrgQuotaResponse)
async def get_org_quota(
    namespace: str,
    ctx: Ctx,
    principal: Principal = Depends(_viewer),
) -> OrgQuotaResponse:
    await enforce_tenant_namespace(ctx, principal, namespace, "inspect organization quotas")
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
    ctx: Ctx,
    principal: Principal = Depends(_system_admin),
) -> OrgQuotaResponse:
    # system_admin only, so no per-namespace access check is needed.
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
        namespace=namespace,
    )
    proj = await ctx.sessions.get_project_by_org(namespace)
    proj_name = (
        proj.name if proj else ("default" if namespace == ctx.settings.agents_namespace else None)
    )
    return await _build_org_quota_response(ctx, namespace, proj_name)
