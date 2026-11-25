"""voiceplane.toml parser, CRD converter, and persistent CLI context configuration."""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voiceplane_common.constants import (
    CRD_API_VERSION,
    CRD_KIND,
    DEFAULT_AGENTS_NAMESPACE,
    ReusePolicy,
    TransportType,
)
from voiceplane_common.crd import (
    EnvVarSpec,
    ScalingSpec,
    SessionSpec,
    TransportsSpec,
    VoiceAgentSpec,
)

DEFAULT_DEPLOY_CONFIG = Path("voiceplane.toml")


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def load_deploy_toml(path: Path) -> tuple[str, VoiceAgentSpec]:
    """Parse a `voiceplane.toml` file into ``(agent_name, VoiceAgentSpec)``."""
    with path.open("rb") as f:
        raw: dict[str, Any] = tomllib.load(f)

    agent_name = raw.get("agent_name")
    if not agent_name:
        raise ValueError(f"{path.name} must define 'agent_name'")

    image = raw.get("image")
    if not image:
        raise ValueError(f"{path.name} must define 'image'")

    scaling_raw = raw.get("scaling") or {}
    session_raw = raw.get("session") or {}
    transports_raw = raw.get("transports") or {}

    secret_refs = _as_str_list(raw.get("secret_sets"))
    pull_secrets = _as_str_list(raw.get("image_pull_secrets"))

    env_list = [
        EnvVarSpec(name=str(k), value=str(v))
        for k, v in (raw.get("env") or {}).items()
    ]

    default_transport = TransportType(transports_raw.get("default", TransportType.LIVEKIT.value))
    reuse_policy = ReusePolicy(scaling_raw.get("reuse_policy", ReusePolicy.NEVER.value))

    # Optional fields absent from the TOML are left to the VoiceAgentSpec defaults.
    optional: dict[str, Any] = {}
    if "image_pull_policy" in raw:
        optional["imagePullPolicy"] = str(raw["image_pull_policy"])

    spec = VoiceAgentSpec(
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
    agent_name: str, spec: VoiceAgentSpec, namespace: str = DEFAULT_AGENTS_NAMESPACE
) -> dict[str, Any]:
    return {
        "apiVersion": CRD_API_VERSION,
        "kind": CRD_KIND,
        "metadata": {"name": agent_name, "namespace": namespace},
        "spec": spec.model_dump(mode="json", exclude_none=True),
    }


# ---------- Persistent Local CLI Context (~/.config/voiceplane/config.toml) ----------


@dataclass
class CLIConfig:
    """User-scoped Voiceplane CLI context persisted with 0600 permissions."""

    gateway_url: str | None = None
    token: str | None = None
    public_api_key: str | None = None
    namespace: str | None = None


def cli_config_path(override: Path | None = None) -> Path:
    """Return the active CLI config file path."""
    if override is not None:
        return override
    env_path = os.getenv("VOICEPLANE_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "voiceplane" / "config.toml"


def _clean_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def load_cli_config(path: Path | None = None) -> CLIConfig:
    """Load the persisted CLI context file if it exists."""
    cfg_path = cli_config_path(path)
    if not cfg_path.is_file():
        return CLIConfig()
    try:
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    except Exception:
        return CLIConfig()
    return CLIConfig(
        gateway_url=_clean_str(raw.get("gateway_url")),
        token=_clean_str(raw.get("token")),
        public_api_key=_clean_str(raw.get("public_api_key")),
        namespace=_clean_str(raw.get("namespace")),
    )


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def save_cli_config(cfg: CLIConfig, path: Path | None = None) -> Path:
    """Persist the CLI context file atomically with strict 0600 permissions."""
    cfg_path = cli_config_path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(cfg_path.parent, stat.S_IRWXU)

    lines: list[str] = ["# Voiceplane CLI configuration (managed by `voiceplane`)"]
    for key, val in (
        ("gateway_url", cfg.gateway_url),
        ("token", cfg.token),
        ("public_api_key", cfg.public_api_key),
        ("namespace", cfg.namespace),
    ):
        if val:
            lines.append(f"{key} = {_toml_quote(val)}")
    payload = "\n".join(lines) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=cfg_path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, cfg_path)
        os.chmod(cfg_path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return cfg_path
