"""Full Pipecat Cloud Management API compatibility router (/v1/users, /v1/organizations/{org}/*).

Allows the official `pipecatcloud` Python SDK (`_API`, `Session`) and `pipecat cloud` CLI
to operate against a self-hosted `pipecat-kubernetes` cluster simply by setting:
    PIPECAT_API_HOST=http://<gateway-host>
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pipecat_k8s_common.crd import PipecatAgentSpec, ScalingSpec, SessionSpec, compute_revision
from pipecat_k8s_common.models import AgentResponse
from pipecat_k8s_common.profiles import AGENT_PROFILES

from pipecat_k8s_gateway.agent_spec_guard import enforce_agent_spec_write
from pipecat_k8s_gateway.auth_service import (
    Principal,
    api_key_owner_for,
    authenticate_private,
    can_manage_scoped_resource,
    enforce_namespace_access,
    enforce_registered_namespace,
    enforce_workload_namespace,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit
from pipecat_k8s_gateway.session_lifecycle import finish_session

logger = logging.getLogger("pipecat_k8s_gateway.routes.pcc_compat")

class _AuditedRoute(APIRoute):
    """Every mutating PCC-compat call is written to the audit ledger (M11).

    Success and failure are both recorded once a caller has authenticated, using the same
    ledger as the native API, so this surface cannot be used to act without a trace.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()
        route_name = self.name

        async def handler(request: Request) -> Response:
            if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
                return await original(request)
            try:
                response = await original(request)
            except HTTPException as exc:
                await _audit_pcc(request, route_name, "failure", exc.status_code)
                raise
            await _audit_pcc(
                request,
                route_name,
                "success" if response.status_code < 400 else "failure",
                response.status_code,
            )
            return response

        return handler


async def _audit_pcc(request: Request, route_name: str, outcome: str, status: int) -> None:
    principal = getattr(request.state, "pcc_principal", None)
    if principal is None:
        return  # unauthenticated attempts are rejected before doing anything
    ctx = request.app.state.ctx
    await record_audit(
        ctx,
        request,
        principal,
        action=f"pcc.{route_name}",
        resource_type="pcc",
        resource_id=request.url.path,
        outcome=outcome,
        details={"method": request.method, "status": status, **request.path_params},
    )


router = APIRouter(prefix="/v1", tags=["pipecat-cloud-compat"], route_class=_AuditedRoute)

CAPABILITIES_HEADER = "Pipecat-Cloud-Capabilities"
SECRETS_BULK_WRITE = "secrets-bulk-write"


def _get_ctx(request: Request) -> GatewayContext:
    return request.app.state.ctx


async def _require_private_auth(
    ctx: GatewayContext, request: Request, authorization: str | None, min_role: str = "operator"
) -> Principal:
    principal = await authenticate_private(ctx, request, authorization, min_role=min_role)
    request.state.pcc_principal = principal
    return principal


async def _resolve_org_namespace(ctx: GatewayContext, principal: Principal, org: str) -> str:
    """Resolve a Pipecat Cloud organization slug to its Kubernetes namespace and enforce RBAC."""
    if org in ("default", ctx.settings.agents_namespace):
        target_ns = ctx.settings.agents_namespace
    else:
        proj = await ctx.sessions.get_project_by_org(org)
        target_ns = proj.namespace if proj is not None else org
    enforce_workload_namespace(target_ns)
    enforce_namespace_access(principal, target_ns)
    await enforce_registered_namespace(ctx, target_ns)
    return target_ns


def _agent_to_pcc_service(agent: AgentResponse, org: str) -> dict[str, Any]:
    return {
        "id": f"{agent.namespace}/{agent.name}",
        "name": agent.name,
        "serviceName": agent.name,
        "organizationId": org,
        "region": "local-k8s",
        "image": agent.spec.image,
        "agentProfile": agent.spec.agentProfile,
        "desiredDeploymentId": agent.revision,
        "activeDeploymentId": agent.revision,
        "reconciledDeploymentId": agent.revision,
        "autoScaling": {
            "minAgents": agent.spec.scaling.minAgents,
            "maxAgents": agent.spec.scaling.maxAgents,
        },
        "secretSet": agent.spec.secretRefs[0] if agent.spec.secretRefs else None,
        "imagePullSecretSet": (
            agent.spec.imagePullSecrets[0] if agent.spec.imagePullSecrets else None
        ),
        "maxSessionDuration": agent.spec.session.maxDurationSeconds,
        "phase": agent.phase,
        "counts": agent.counts.model_dump(),
        "createdAt": agent.createdAt,
        "updatedAt": agent.createdAt,
        "deletedAt": None,
    }


def _pcc_deploy_payload_to_spec(payload: dict[str, Any]) -> tuple[str, PipecatAgentSpec]:
    name = payload.get("serviceName") or payload.get("agentName") or payload.get("name")
    if not name:
        raise HTTPException(status_code=400, detail="Missing 'serviceName' in deploy payload")

    image = payload.get("image")
    if not image:
        raise HTTPException(status_code=400, detail="Missing 'image' in deploy payload")

    auto_scaling = payload.get("autoScaling") or {}
    min_agents = int(auto_scaling.get("minAgents", 0) or 0)
    max_agents = int(auto_scaling.get("maxAgents", max(10, min_agents)) or max(10, min_agents))

    secret_refs: list[str] = []
    if payload.get("secretSet"):
        secret_refs.append(str(payload["secretSet"]))

    pull_secrets: list[str] = []
    if payload.get("imagePullSecretSet"):
        pull_secrets.append(str(payload["imagePullSecretSet"]))

    resources = payload.get("resources")
    max_duration = int(payload.get("maxSessionDuration") or 3600)

    spec = PipecatAgentSpec(
        image=str(image),
        agentProfile=str(payload.get("agentProfile") or "agent-1x"),
        resources=resources if isinstance(resources, dict) else None,
        scaling=ScalingSpec(minAgents=min_agents, maxAgents=max_agents),
        session=SessionSpec(maxDurationSeconds=max_duration),
        secretRefs=secret_refs,
        imagePullSecrets=pull_secrets,
    )
    return str(name), spec


# ---------- Identity, Organizations, Regions, Profiles ----------


@router.get("/users")
async def pcc_whoami(
    request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    return {
        "user": {
            "id": principal.subject,
            "email": principal.email,
            "name": principal.name,
            "role": principal.role,
        }
    }


@router.get("/organizations/{org}/apiKeys")
async def pcc_list_api_keys(
    org: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    keys = await ctx.sessions.list_api_keys()
    if principal.is_system_admin:
        filtered = [
            k for k in keys if "*" in k.allowedNamespaces or target_ns in k.allowedNamespaces
        ]
    else:
        filtered = [
            k
            for k in keys
            if k.role != "system_admin"
            and "*" not in k.allowedNamespaces
            and target_ns in k.allowedNamespaces
            and (
                "*" in principal.allowed_namespaces
                or all(ns in principal.allowed_namespaces for ns in k.allowedNamespaces)
            )
        ]
    return {
        "apiKeys": [
            {
                "id": k.id,
                "name": k.name,
                "type": k.keyType,
                "prefix": k.keyPrefix,
                "allowedNamespaces": k.allowedNamespaces,
                "createdAt": k.createdAt.isoformat(),
                "lastUsedAt": k.lastUsedAt.isoformat() if k.lastUsedAt else None,
                "revokedAt": k.revokedAt.isoformat() if k.revokedAt else None,
            }
            for k in filtered
        ]
    }


@router.post("/organizations/{org}/apiKeys")
async def pcc_create_api_key(
    org: str,
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    key_type = str(payload.get("type") or "public")
    if key_type not in ("public", "private"):
        key_type = "public"
    principal = await _require_private_auth(
        ctx, request, authorization, min_role="admin" if key_type == "private" else "operator"
    )
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    # H8: an organization key is always bound to that organization's namespace. Cluster-wide
    # keys are only issued through the native API with an explicit allowedNamespaces=["*"].
    allowed_ns = [target_ns]
    try:
        created = await ctx.sessions.create_api_key(
            name=str(payload.get("name") or "api-key"),
            key_type=key_type,
            role="operator" if key_type == "public" else "admin",
            created_by=principal.email,
            allowed_namespaces=allowed_ns,
            owner_user_id=await api_key_owner_for(ctx, principal),
        )
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {
        "id": created.id,
        "name": created.name,
        "type": created.keyType,
        "key": created.key,
        "apiKey": created.key,
        "prefix": created.keyPrefix,
        "allowedNamespaces": created.allowedNamespaces,
        "createdAt": created.createdAt.isoformat(),
    }


@router.delete("/organizations/{org}/apiKeys/{key_id}")
async def pcc_revoke_api_key(
    org: str, key_id: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    target_key = await ctx.sessions.get_api_key(key_id)
    if target_key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    if not can_manage_scoped_resource(principal, target_key.role, target_key.allowedNamespaces) or (
        not principal.is_system_admin and target_ns not in target_key.allowedNamespaces
    ):
        raise HTTPException(
            status_code=403, detail="Insufficient permissions to revoke this API key"
        )
    revoked = await ctx.sessions.revoke_api_key(key_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail="API key not found")
    return {
        "id": revoked.id,
        "revoked": True,
        "revokedAt": revoked.revokedAt.isoformat() if revoked.revokedAt else None,
    }


@router.get("/organizations")
async def pcc_organizations(
    request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    default_ns = ctx.settings.agents_namespace
    is_all = principal.is_system_admin or "*" in principal.allowed_namespaces

    orgs: list[dict[str, Any]] = []
    if is_all or default_ns in principal.allowed_namespaces:
        orgs.append(
            {
                "id": "default",
                "name": "default",
                "verboseName": f"Default ({default_ns})",
                "namespace": default_ns,
            }
        )

    for proj in await ctx.sessions.list_projects():
        if proj.namespace == default_ns:
            continue
        if is_all or proj.namespace in principal.allowed_namespaces:
            orgs.append(
                {
                    "id": proj.name,
                    "projectId": proj.id,
                    "name": proj.name,
                    "verboseName": proj.description or f"{proj.name} ({proj.namespace})",
                    "namespace": proj.namespace,
                }
            )
    return {"organizations": orgs}


@router.get("/organizations/{org}/regions")
async def pcc_regions(
    org: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    return {
        "regions": [
            {
                "code": "local-k8s",
                "regionKey": "local-k8s",
                "display_name": "Self-Hosted Kubernetes",
                "displayName": "Self-Hosted Kubernetes",
                "selfHosted": True,
                "workloadsNamespace": target_ns,
            }
        ]
    }


@router.get("/organizations/{org}/agent-profiles")
async def pcc_agent_profiles(
    org: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    await _resolve_org_namespace(ctx, principal, org)
    profiles = [
        {
            "apiName": name,
            "displayName": name,
            "resources": {
                "cpu": cfg["requests"]["cpu"],
                "memory": cfg["requests"]["memory"],
            },
            "custom": name == "agent-gpu-small",
            "enabled": True,
        }
        for name, cfg in AGENT_PROFILES.items()
    ]
    return {"profiles": profiles}


# ---------- Services (Agents) ----------


@router.get("/organizations/{org}/services")
async def pcc_list_services(
    org: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    agents = await ctx.k8s.list_agents(namespace=target_ns)
    return {"services": [_agent_to_pcc_service(a, org) for a in agents]}


@router.get("/organizations/{org}/services/{service}")
async def pcc_get_service(
    org: str, service: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    agent = await ctx.k8s.get_agent(service, namespace=target_ns)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent '{service}' not found")
    return {"body": _agent_to_pcc_service(agent, org)}


@router.post("/organizations/{org}/services")
@router.put("/organizations/{org}/services")
async def pcc_deploy_service(
    org: str,
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    name, spec = _pcc_deploy_payload_to_spec(payload)
    # B1: the same deploy checks as POST /v1/agents (quota, Secret types, isolation).
    await enforce_agent_spec_write(ctx, principal, name, target_ns, spec)
    agent = await ctx.k8s.upsert_agent(name=name, spec=spec, namespace=target_ns)
    await ctx.sessions.record_agent_revision(
        namespace=target_ns,
        agent_name=name,
        revision=compute_revision(spec),
        spec_dict=spec.model_dump(mode="json", exclude_none=True),
        bot_code=None,
        created_by=principal.email,
        note="Deployed via Pipecat Cloud compatible API",
    )
    svc = _agent_to_pcc_service(agent, org)
    return {"service": svc, "body": svc, "deploymentId": agent.revision}


@router.delete("/organizations/{org}/services/{service}")
async def pcc_delete_service(
    org: str, service: str, request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    deleted = await ctx.k8s.delete_agent(service, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Agent '{service}' not found")
    if hasattr(ctx.k8s, "delete_agent_code_configmap"):
        await ctx.k8s.delete_agent_code_configmap(service, namespace=target_ns)
    return {"deleted": True, "serviceName": service}


@router.get("/organizations/{org}/services/{service}/logs")
async def pcc_service_logs(
    org: str,
    service: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=2000),
    sessionId: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    pods = await ctx.k8s.list_pods(agent_name=service, namespace=target_ns)
    if sessionId:
        pods = [p for p in pods if p.sessionId == sessionId]
    logs: list[dict[str, Any]] = []
    for pod in pods[:5]:
        try:
            async for line in ctx.k8s.stream_pod_logs(
                pod.name, namespace=target_ns, tail_lines=limit, follow=False
            ):
                logs.append({"pod": pod.name, "log": line})
                if len(logs) >= limit:
                    break
        except Exception:
            continue
    return {"logs": logs[:limit]}


# ---------- Service Sessions ----------


@router.get("/organizations/{org}/services/{service}/sessions")
async def pcc_list_service_sessions(
    org: str,
    service: str,
    request: Request,
    endState: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    sessions = await ctx.sessions.list_sessions(
        agent_name=service, status=endState, namespace=target_ns
    )
    return {"sessions": [s.model_dump(mode="json") for s in sessions]}


@router.get("/organizations/{org}/services/{service}/sessions/{session_id}")
async def pcc_get_service_session(
    org: str,
    service: str,
    session_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="viewer")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    session = await ctx.sessions.get_session(session_id)
    if session is None or session.agentName != service or session.namespace != target_ns:
        raise HTTPException(status_code=404, detail="Session not found")
    return session.model_dump(mode="json")


@router.delete("/organizations/{org}/services/{service}/sessions/{session_id}")
async def pcc_terminate_service_session(
    org: str,
    service: str,
    session_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    session = await ctx.sessions.get_session(session_id)
    if session is None or session.agentName != service or session.namespace != target_ns:
        raise HTTPException(status_code=404, detail="Session not found")

    if session.status == "active":
        await finish_session(
            ctx,
            session,
            status="cancelled",
            exit_reason="Terminated via Pipecat Cloud Compat API",
            stop_runner=True,
            delete_livekit_room=True,
        )
    return {"terminated": True, "sessionId": session_id}


# ---------- Secrets ----------


@router.get("/organizations/{org}/secrets")
async def pcc_list_secrets(
    org: str, request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    secrets = await ctx.k8s.list_secrets(namespace=target_ns)
    sets = [
        {
            "name": s.name,
            "isImagePullSecret": s.type == "kubernetes.io/dockerconfigjson",
            "region": "local-k8s",
            "status": "ready",
            "keys": s.keys,
            "createdAt": s.createdAt,
        }
        for s in secrets
    ]
    return JSONResponse(
        {"sets": sets},
        headers={CAPABILITIES_HEADER: SECRETS_BULK_WRITE},
    )


@router.get("/organizations/{org}/secrets/{secret_set}")
async def pcc_get_secret_set(
    org: str,
    secret_set: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    s = await ctx.k8s.get_secret(secret_set, namespace=target_ns)
    if s is None:
        return JSONResponse(
            {"error": f"Secret set '{secret_set}' not found", "code": "PCC-404"},
            status_code=404,
            headers={CAPABILITIES_HEADER: SECRETS_BULK_WRITE},
        )
    return JSONResponse(
        {
            "secrets": [{"fieldName": k, "secretKey": k} for k in s.keys],
            "region": "local-k8s",
            "status": "ready",
            "isImagePullSecret": s.type == "kubernetes.io/dockerconfigjson",
        },
        headers={CAPABILITIES_HEADER: SECRETS_BULK_WRITE},
    )


@router.put("/organizations/{org}/secrets/{secret_set}")
async def pcc_upsert_secret_set(
    org: str,
    secret_set: str,
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)

    # Image pull secret format: {"host": ..., "username": ..., "password": ...}
    if payload.get("isImagePullSecret") or ("host" in payload and "username" in payload):
        summary = await ctx.k8s.upsert_image_pull_secret(
            name=secret_set,
            server=str(
                payload.get("host") or payload.get("server") or "https://index.docker.io/v1/"
            ),
            username=str(payload["username"]),
            password=str(payload["password"]),
            namespace=target_ns,
        )
        return JSONResponse(
            {"name": summary.name, "status": "ready", "keys": summary.keys},
            headers={CAPABILITIES_HEADER: SECRETS_BULK_WRITE},
        )

    kv: dict[str, str] = {}
    if isinstance(payload.get("secrets"), list):
        for item in payload["secrets"]:
            if isinstance(item, dict) and "secretKey" in item and "secretValue" in item:
                kv[str(item["secretKey"])] = str(item["secretValue"])
    elif "secretKey" in payload and "secretValue" in payload:
        kv[str(payload["secretKey"])] = str(payload["secretValue"])
    else:
        for k, v in payload.items():
            if k not in {"region", "isImagePullSecret"} and isinstance(v, str):
                kv[k] = v

    summary = await ctx.k8s.upsert_secret_set(name=secret_set, data=kv, namespace=target_ns)
    return JSONResponse(
        {
            "name": summary.name,
            "status": "ready",
            "secrets": [{"fieldName": k, "secretKey": k} for k in summary.keys],
        },
        headers={CAPABILITIES_HEADER: SECRETS_BULK_WRITE},
    )


@router.post("/organizations/{org}/secrets/references")
async def pcc_reference_secret(
    org: str,
    payload: dict[str, Any],
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    name = str(payload.get("name", ""))
    if not name:
        raise HTTPException(status_code=400, detail="Missing 'name'")
    existing = await ctx.k8s.get_secret(name, namespace=target_ns)
    if existing is None:
        raise HTTPException(
            status_code=404,
            detail=f"Kubernetes Secret '{name}' not found in namespace '{target_ns}'",
        )
    return {"name": existing.name, "region": "local-k8s", "status": "ready"}


@router.delete("/organizations/{org}/secrets/{secret_set}/{secret_name}")
async def pcc_delete_secret_field(
    org: str,
    secret_set: str,
    secret_name: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    removed = await ctx.k8s.delete_secret_key(secret_set, secret_name, namespace=target_ns)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Secret key '{secret_name}' not found")
    return {"secretKey": secret_name, "deleted": True}


@router.delete("/organizations/{org}/secrets/{secret_set}")
async def pcc_delete_secret_set(
    org: str,
    secret_set: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> Response:
    ctx = _get_ctx(request)
    principal = await _require_private_auth(ctx, request, authorization, min_role="operator")
    target_ns = await _resolve_org_namespace(ctx, principal, org)
    deleted = await ctx.k8s.delete_secret(secret_set, namespace=target_ns)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Secret set '{secret_set}' not found")
    return Response(status_code=204)
