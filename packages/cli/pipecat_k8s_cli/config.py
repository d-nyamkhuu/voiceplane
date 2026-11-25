"""pcc-deploy.toml parser and CRD converter."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from pipecat_k8s_common.constants import (
    CRD_API_VERSION,
    CRD_KIND,
    DEFAULT_AGENTS_NAMESPACE,
    ReusePolicy,
    TransportType,
)
from pipecat_k8s_common.crd import (
    EnvVarSpec,
    PipecatAgentSpec,
    ScalingSpec,
    SessionSpec,
    TransportsSpec,
)


def load_pcc_deploy_toml(path: Path) -> tuple[str, PipecatAgentSpec]:
    """Parse a Pipecat Cloud-compatible `pcc-deploy.toml` into (agent_name, PipecatAgentSpec)."""
    with path.open("rb") as f:
        raw: dict[str, Any] = tomllib.load(f)

    agent_name = raw.get("agent_name")
    if not agent_name:
        raise ValueError("pcc-deploy.toml must define 'agent_name'")

    image = raw.get("image")
    if not image:
        raise ValueError("pcc-deploy.toml must define 'image'")

    scaling_raw = raw.get("scaling") or {}
    session_raw = raw.get("session") or {}
    transports_raw = raw.get("transports") or {}

    secret_refs: list[str] = []
    if raw.get("secret_set"):
        secret_refs.append(str(raw["secret_set"]))
    if isinstance(raw.get("secret_sets"), list):
        secret_refs.extend(str(s) for s in raw["secret_sets"])

    pull_secrets: list[str] = []
    if raw.get("image_credentials"):
        pull_secrets.append(str(raw["image_credentials"]))
    if isinstance(raw.get("image_pull_secrets"), list):
        pull_secrets.extend(str(s) for s in raw["image_pull_secrets"])

    env_list = [
        EnvVarSpec(name=str(k), value=str(v))
        for k, v in (raw.get("env") or {}).items()
    ]

    default_transport = TransportType(transports_raw.get("default", TransportType.LIVEKIT.value))
    reuse_policy = ReusePolicy(scaling_raw.get("reuse_policy", ReusePolicy.NEVER.value))

    # Optional fields absent from the TOML are left to the PipecatAgentSpec defaults.
    optional: dict[str, Any] = {}
    if "image_pull_policy" in raw:
        optional["imagePullPolicy"] = str(raw["image_pull_policy"])

    spec = PipecatAgentSpec(
        image=str(image),
        imagePullSecrets=pull_secrets,
        agentProfile=str(raw.get("agent_profile", "agent-1x")),
        resources=raw.get("resources"),
        scaling=ScalingSpec(
            minAgents=int(scaling_raw.get("min_agents", 0)),
            maxAgents=int(scaling_raw.get("max_agents", 10)),
            cooldownSeconds=int(scaling_raw.get("cooldown_seconds", 300)),
            reusePolicy=reuse_policy,
            coldStartTimeoutSeconds=int(scaling_raw.get("cold_start_timeout_seconds", 60)),
        ),
        session=SessionSpec(
            maxDurationSeconds=int(session_raw.get("max_session_duration", 3600)),
            idleTimeoutSeconds=int(session_raw.get("idle_timeout_seconds", 300)),
            drainGracePeriodSeconds=int(session_raw.get("drain_grace_period_seconds", 3600)),
        ),
        transports=TransportsSpec(default=default_transport),
        secretRefs=secret_refs,
        env=env_list,
        **optional,
    )
    return str(agent_name), spec


def to_crd_manifest(
    agent_name: str, spec: PipecatAgentSpec, namespace: str = DEFAULT_AGENTS_NAMESPACE
) -> dict[str, Any]:
    return {
        "apiVersion": CRD_API_VERSION,
        "kind": CRD_KIND,
        "metadata": {"name": agent_name, "namespace": namespace},
        "spec": spec.model_dump(mode="json", exclude_none=True),
    }
