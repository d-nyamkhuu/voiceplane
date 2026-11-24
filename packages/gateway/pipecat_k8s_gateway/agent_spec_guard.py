"""Deploy-time checks shared by every route that writes a PipecatAgent spec (review B1).

``POST /v1/agents``, canary updates, rollback, canary promotion and the Pipecat-Cloud-compatible
deploy route all call :func:`enforce_agent_spec_write` right before ``k8s.upsert_agent``, so a
spec can no longer reach the cluster through a writer that skips a check.
"""

from __future__ import annotations

from fastapi import HTTPException
from pipecat_k8s_common.crd import PipecatAgentSpec

from pipecat_k8s_gateway.auth_service import Principal
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.webhooks import emit_event

DOCKER_CONFIG_SECRET_TYPE = "kubernetes.io/dockerconfigjson"


def managed_code_configmap(agent_name: str) -> str:
    return f"pipecat-code-{agent_name}"[:63].rstrip("-")


def canary_code_configmap(agent_name: str) -> str:
    return f"{f'pipecat-code-{agent_name}'[:56].rstrip('-')}-canary"


async def _enforce_max_agents(ctx: GatewayContext, name: str, namespace: str) -> None:
    quota = await ctx.sessions.get_org_quota(namespace)
    if quota is None or quota.max_agents is None:
        return
    if await ctx.k8s.get_agent(name, namespace=namespace) is not None:
        return
    current = await ctx.k8s.list_agents(namespace=namespace)
    if len(current) < quota.max_agents:
        return
    await emit_event(
        ctx,
        "quota.exceeded",
        {
            "namespace": namespace,
            "quota": "maxAgents",
            "limit": quota.max_agents,
            "used": len(current),
        },
        namespace=namespace,
    )
    raise HTTPException(
        status_code=429,
        detail=(
            f"Organization '{namespace}' reached its agent quota "
            f"({len(current)}/{quota.max_agents})"
        ),
    )


async def _enforce_secret_types(
    ctx: GatewayContext, namespace: str, secret_refs: list[str], pull_secrets: list[str]
) -> None:
    """M1: ``secretRefs`` name only Opaque Secrets; pull secrets only dockerconfigjson."""
    get_secret_type = getattr(ctx.k8s, "get_secret_type", None)
    if not callable(get_secret_type) or not getattr(ctx.k8s, "connected", False):
        return
    for ref in dict.fromkeys([*secret_refs, *pull_secrets]):
        allowed = (
            {DOCKER_CONFIG_SECRET_TYPE}
            if ref in pull_secrets and ref not in secret_refs
            else {"Opaque"}
        )
        sec_type = await get_secret_type(ref, namespace)
        if sec_type is not None and sec_type not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Secret '{ref}' has type '{sec_type}', which agents may not mount",
            )


async def _enforce_isolation(ctx: GatewayContext, namespace: str) -> None:
    """H7: never deploy into a namespace whose isolation is not in place."""
    ensure_isolation = getattr(ctx.k8s, "ensure_tenant_isolation", None)
    if not callable(ensure_isolation):
        return
    try:
        await ensure_isolation(namespace, ctx.settings)
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Tenant isolation for '{namespace}' could not be verified",
        ) from exc


async def enforce_agent_spec_write(
    ctx: GatewayContext,
    principal: Principal,
    name: str,
    namespace: str,
    spec: PipecatAgentSpec,
) -> None:
    """Validate ``spec`` (stable and canary tracks) before it is written for ``name``.

    The namespace itself must already have passed the caller's access checks.
    """
    if spec.serviceAccountName and not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail="Specifying a custom serviceAccountName requires 'system_admin' role",
        )

    # M2: code ConfigMaps are always the managed ones for this agent, never caller-chosen.
    managed_cm = managed_code_configmap(name)
    canary_cm = canary_code_configmap(name)
    if spec.codeConfigMap not in (None, managed_cm):
        raise HTTPException(
            status_code=400,
            detail=f"codeConfigMap may only reference the managed ConfigMap '{managed_cm}'",
        )
    if spec.canary is not None and spec.canary.codeConfigMap not in (None, canary_cm):
        raise HTTPException(
            status_code=400,
            detail=f"canary.codeConfigMap may only reference '{canary_cm}'",
        )

    await _enforce_max_agents(ctx, name, namespace)

    secret_refs = list(spec.secretRefs)
    pull_secrets = list(spec.imagePullSecrets)
    if spec.canary is not None:
        secret_refs += list(spec.canary.secretRefs or [])
        pull_secrets += list(spec.canary.imagePullSecrets or [])
    await _enforce_secret_types(ctx, namespace, secret_refs, pull_secrets)

    await _enforce_isolation(ctx, namespace)
