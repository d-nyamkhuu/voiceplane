"""FastAPI dependencies shared by the gateway routers.

Every factory here is memoized, so ``require_role("operator")`` is the same callable each time
and FastAPI authenticates a request once even when several dependencies need the principal.

Tenant namespace scoping comes in distinct, deliberately separate flavours (they were security
remediated one by one; do not merge them):

- :func:`resolved_namespace_or_all` -- list/overview reads. ``namespace`` omitted: the caller's
  default org (see ``resolve_target_namespace``). ``*`` is accepted (system_admin only).
- :func:`resolved_concrete_namespace` -- single-object reads/writes. Same resolution, but ``*``
  is rejected with 400.
- :func:`explicit_concrete_namespace` -- ``namespace`` omitted means the cluster's default agents
  namespace, never the caller's single org; ``*`` is rejected with 400.
- :func:`enforce_tenant_namespace` -- the plain check behind the two concrete flavours, for
  namespaces that come from a body or path instead of the ``namespace`` query parameter.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import cache
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi.requests import HTTPConnection
from pipecat_k8s_common.models import AgentResponse, SessionRecordResponse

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
from pipecat_k8s_gateway.transports.livekit import LiveKitProvisioner


def get_ctx(conn: HTTPConnection) -> GatewayContext:
    """The gateway's shared :class:`GatewayContext` (set on ``app.state`` by the lifespan).

    Works for both HTTP requests and WebSockets.
    """
    return conn.app.state.ctx


Ctx = Annotated[GatewayContext, Depends(get_ctx)]


@cache
def require_role(min_role: str) -> Callable[..., Awaitable[Principal]]:
    """Authenticated management principal (Bearer header or session cookie) of ``min_role``+.

    401 when unauthenticated, 403 when the role is too low (see ``authenticate_private``).
    """

    async def authenticated_principal(
        request: Request, authorization: str | None = Header(default=None)
    ) -> Principal:
        return await authenticate_private(
            get_ctx(request), request, authorization, min_role=min_role
        )

    return authenticated_principal


# ---------- Tenant namespace scoping ----------


@dataclass(frozen=True)
class TenantScope:
    principal: Principal
    namespace: str


ScopeDependency = Callable[..., Awaitable[TenantScope]]


async def enforce_tenant_namespace(
    ctx: GatewayContext, principal: Principal, namespace: str, action: str
) -> None:
    """A concrete, non-reserved, registered namespace the principal may access.

    400 for ``*``; 403 for a control-plane namespace, a namespace outside the principal's
    grants, or one that is neither the default agents namespace nor a live project.
    """
    enforce_concrete_namespace(namespace, action)
    enforce_workload_namespace(namespace)
    enforce_namespace_access(principal, namespace)
    await enforce_registered_namespace(ctx, namespace)


@cache
def resolved_namespace_or_all(
    min_role: str, action: str = "access this organization"
) -> ScopeDependency:
    """``?namespace=`` for listings: resolved to the caller's org when omitted, ``*`` allowed.

    Omitted: system_admin / ``*``-scoped callers and callers granted the default namespace get
    the default agents namespace; a single-org caller gets that org; anyone else gets 400
    "Specify an organization/namespace to {action}". ``*`` needs system_admin (else 403); any
    other value must be a non-reserved (403), granted (403) and registered (403) namespace.
    """
    role_dep = require_role(min_role)

    async def namespace_or_all(
        request: Request,
        namespace: str | None = Query(default=None),
        principal: Principal = Depends(role_dep),
    ) -> TenantScope:
        ctx = get_ctx(request)
        target_ns = resolve_target_namespace(
            principal, namespace, ctx.settings.agents_namespace, action=action
        )
        if target_ns != "*":
            enforce_workload_namespace(target_ns)
        enforce_namespace_access(principal, target_ns)
        await enforce_registered_namespace(ctx, target_ns)
        return TenantScope(principal, target_ns)

    return namespace_or_all


@cache
def resolved_concrete_namespace(min_role: str, action: str) -> ScopeDependency:
    """``?namespace=`` for one org: resolved like :func:`resolved_namespace_or_all` when
    omitted, then :func:`enforce_tenant_namespace` (``*`` -> 400 "Select a specific ...")."""
    role_dep = require_role(min_role)

    async def concrete_namespace(
        request: Request,
        namespace: str | None = Query(default=None),
        principal: Principal = Depends(role_dep),
    ) -> TenantScope:
        ctx = get_ctx(request)
        target_ns = resolve_target_namespace(
            principal, namespace, ctx.settings.agents_namespace, action=action
        )
        await enforce_tenant_namespace(ctx, principal, target_ns, action)
        return TenantScope(principal, target_ns)

    return concrete_namespace


@cache
def explicit_concrete_namespace(min_role: str, action: str) -> ScopeDependency:
    """``?namespace=`` or, when omitted, the default agents namespace -- with no single-org
    auto-targeting, so a caller without access to the default namespace gets 403, not their
    org -- then :func:`enforce_tenant_namespace`."""
    role_dep = require_role(min_role)

    async def explicit_namespace(
        request: Request,
        namespace: str | None = Query(default=None),
        principal: Principal = Depends(role_dep),
    ) -> TenantScope:
        ctx = get_ctx(request)
        target_ns = namespace or ctx.settings.agents_namespace
        await enforce_tenant_namespace(ctx, principal, target_ns, action)
        return TenantScope(principal, target_ns)

    return explicit_namespace


# ---------- Scoped objects ----------


@dataclass(frozen=True)
class ScopedAgent:
    principal: Principal
    namespace: str
    agent: AgentResponse


@cache
def get_agent_or_404(min_role: str, action: str) -> Callable[..., Awaitable[ScopedAgent]]:
    """The ``{name}`` agent in a :func:`resolved_concrete_namespace` org, else 404."""
    scope_dep = resolved_concrete_namespace(min_role, action)

    async def scoped_agent(
        name: str, request: Request, scope: TenantScope = Depends(scope_dep)
    ) -> ScopedAgent:
        agent = await get_ctx(request).k8s.get_agent(name, namespace=scope.namespace)
        if agent is None:
            raise HTTPException(status_code=404, detail=f"Agent '{name}' not found")
        return ScopedAgent(scope.principal, scope.namespace, agent)

    return scoped_agent


@dataclass(frozen=True)
class ScopedSession:
    principal: Principal
    session: SessionRecordResponse


@cache
def get_session_scoped(min_role: str) -> Callable[..., Awaitable[ScopedSession]]:
    """The ``{session_id}`` session record (404 "Session not found"), then 403 unless the
    principal may access the session's namespace (no workload or registered-namespace check)."""
    role_dep = require_role(min_role)

    async def scoped_session(
        session_id: str, request: Request, principal: Principal = Depends(role_dep)
    ) -> ScopedSession:
        session = await get_ctx(request).sessions.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        enforce_namespace_access(principal, session.namespace)
        return ScopedSession(principal, session)

    return scoped_session


@cache
def require_livekit(detail: str = "LiveKit is not enabled") -> Callable[..., LiveKitProvisioner]:
    """The platform LiveKit provisioner, or 400 ``detail`` when LiveKit is off.

    Declare it after the principal dependency so authentication still comes first.
    """

    def livekit(request: Request) -> LiveKitProvisioner:
        provisioner = get_ctx(request).livekit
        if provisioner is None:
            raise HTTPException(status_code=400, detail=detail)
        return provisioner

    return livekit
