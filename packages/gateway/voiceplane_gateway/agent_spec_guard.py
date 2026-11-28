"""Deploy-time checks shared by every route that writes a VoiceAgent spec (review B1).

``POST /v1/agents``, canary updates, rollback, and canary promotion all call
:func:`enforce_agent_spec_write` right before ``k8s.upsert_agent``, so a spec can no longer reach
the cluster through a writer that skips a check.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException
from voiceplane_common.constants import (
    canary_code_configmap_name,
    code_configmap_name,
    legacy_canary_code_configmap_name,
)
from voiceplane_common.crd import VoiceAgentSpec

from voiceplane_gateway.auth_service import Principal
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.webhooks import emit_event

logger = logging.getLogger("voiceplane_gateway.agent_spec_guard")

DOCKER_CONFIG_SECRET_TYPE = "kubernetes.io/dockerconfigjson"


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
    if not ctx.k8s.connected:
        return
    for ref in dict.fromkeys([*secret_refs, *pull_secrets]):
        allowed = (
            {DOCKER_CONFIG_SECRET_TYPE}
            if ref in pull_secrets and ref not in secret_refs
            else {"Opaque"}
        )
        sec_type = await ctx.k8s.get_secret_type(ref, namespace)
        if sec_type is not None and sec_type not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Secret '{ref}' has type '{sec_type}', which agents may not mount",
            )


async def _enforce_isolation(ctx: GatewayContext, namespace: str) -> None:
    """H7: never deploy into a namespace whose isolation is not in place."""
    try:
        await ctx.k8s.ensure_tenant_isolation(namespace, ctx.settings)
    except Exception as exc:
        logger.exception("Tenant isolation for %s could not be applied", namespace)
        raise HTTPException(
            status_code=502,
            detail=f"Tenant isolation for '{namespace}' could not be verified",
        ) from exc


async def enforce_agent_spec_write(
    ctx: GatewayContext,
    principal: Principal,
    name: str,
    namespace: str,
    spec: VoiceAgentSpec,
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
    managed_cm = code_configmap_name(name)
    canary_cm = canary_code_configmap_name(name)
    # Canaries started before SPEC-3 still reference the old name until they end.
    legacy_canary_cm = legacy_canary_code_configmap_name(name)
    if spec.codeConfigMap not in (None, managed_cm):
        raise HTTPException(
            status_code=400,
            detail=f"codeConfigMap may only reference the managed ConfigMap '{managed_cm}'",
        )
    if spec.canary is not None and spec.canary.codeConfigMap not in (
        None,
        canary_cm,
        legacy_canary_cm,
    ):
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
