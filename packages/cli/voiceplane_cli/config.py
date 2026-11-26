"""voiceplane.toml parser, CRD converter, and persistent CLI context configuration."""

from __future__ import annotations

import contextlib
import copy
import os
import stat
import tempfile
import tomllib
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from voiceplane_common.constants import (
    CRD_API_VERSION,
    CRD_KIND,
    DEFAULT_AGENTS_NAMESPACE,
    ReusePolicy,
    TransportType,
)
from voiceplane_common.crd import VoiceAgentSpec

DEFAULT_DEPLOY_CONFIG = Path("voiceplane.toml")
DEFAULT_RUNNER_IMAGE = "ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0"


class LoadedDeployConfig(tuple):  # type: ignore[type-arg]
    """2-tuple ``(agent_name, spec)`` with ``.bot_code`` and ``.bot_file`` attributes."""

    name: str
    spec: VoiceAgentSpec
    bot_code: str | None
    bot_file: Path | None

    def __new__(
        cls,
        name: str,
        spec: VoiceAgentSpec,
        bot_code: str | None = None,
        bot_file: Path | None = None,
    ) -> LoadedDeployConfig:
        instance = super().__new__(cls, (name, spec))
        instance.name = name
        instance.spec = spec
        instance.bot_code = bot_code
        instance.bot_file = bot_file
        return instance


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _as_cmd_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    raise ValueError(f"Expected string or list of strings, got {type(value).__name__}")


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _pick(mapping: dict[str, Any], *keys: str) -> tuple[bool, Any]:
    for k in keys:
        if k in mapping:
            return True, mapping[k]
    return False, None


def _overlay_scaling(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    found, val = _pick(raw, "min_agents", "minAgents")
    if found:
        out["minAgents"] = int(val)
    found, val = _pick(raw, "max_agents", "maxAgents")
    if found:
        out["maxAgents"] = int(val)
    found, val = _pick(raw, "cooldown_seconds", "cooldownSeconds")
    if found:
        out["cooldownSeconds"] = int(val)
    found, val = _pick(raw, "reuse_policy", "reusePolicy")
    if found:
        out["reusePolicy"] = ReusePolicy(val)
    found, val = _pick(raw, "cold_start_timeout_seconds", "coldStartTimeoutSeconds")
    if found:
        out["coldStartTimeoutSeconds"] = int(val)
    return out


def _overlay_session(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    found, val = _pick(raw, "max_session_duration", "max_duration_seconds", "maxDurationSeconds")
    if found:
        out["maxDurationSeconds"] = int(val)
    found, val = _pick(raw, "idle_timeout_seconds", "idleTimeoutSeconds")
    if found:
        out["idleTimeoutSeconds"] = int(val)
    found, val = _pick(raw, "drain_grace_period_seconds", "drainGracePeriodSeconds")
    if found:
        out["drainGracePeriodSeconds"] = int(val)
    return out


def _overlay_observability(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    found, val = _pick(raw, "enable_otel", "enableOtel")
    if found:
        out["enableOtel"] = bool(val)
    found, val = _pick(raw, "otlp_endpoint", "otlpEndpoint")
    if found:
        out["otlpEndpoint"] = _opt_str(val)
    found, val = _pick(raw, "capture_transcripts", "captureTranscripts")
    if found:
        out["captureTranscripts"] = bool(val)
    found, val = _pick(raw, "capture_tool_payloads", "captureToolPayloads")
    if found:
        out["captureToolPayloads"] = bool(val)
    found, val = _pick(raw, "auto_record", "autoRecord")
    if found:
        out["autoRecord"] = bool(val)
    return out


def _overlay_transports(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    if "default" in raw:
        raw_default = raw["default"]
        if isinstance(raw_default, str) and raw_default.strip().lower() in ("webrtc", "whip"):
            out["default"] = TransportType.SMALLWEBRTC
        else:
            out["default"] = TransportType(raw_default)

    if isinstance(raw.get("livekit"), dict):
        lk_raw = raw["livekit"]
        lk = dict(out.get("livekit") or {})
        if "enabled" in lk_raw:
            lk["enabled"] = bool(lk_raw["enabled"])
        if "url" in lk_raw:
            lk["url"] = _opt_str(lk_raw["url"])
        found, val = _pick(lk_raw, "internal_url", "internalUrl")
        if found:
            lk["internalUrl"] = _opt_str(val)
        found, val = _pick(lk_raw, "secret_ref", "secretRef")
        if found:
            lk["secretRef"] = _opt_str(val)
        out["livekit"] = lk

    if isinstance(raw.get("daily"), dict):
        daily_raw = raw["daily"]
        daily = dict(out.get("daily") or {})
        if "enabled" in daily_raw:
            daily["enabled"] = bool(daily_raw["enabled"])
        found, val = _pick(daily_raw, "api_url", "apiUrl")
        if found:
            daily["apiUrl"] = _opt_str(val)
        found, val = _pick(daily_raw, "secret_ref", "secretRef")
        if found:
            daily["secretRef"] = _opt_str(val)
        out["daily"] = daily

    if isinstance(raw.get("websocket"), dict):
        ws_raw = raw["websocket"]
        ws = dict(out.get("websocket") or {})
        if "enabled" in ws_raw:
            ws["enabled"] = bool(ws_raw["enabled"])
        found, val = _pick(ws_raw, "telephony_providers", "telephonyProviders")
        if found:
            ws["telephonyProviders"] = _as_str_list(val)
        out["websocket"] = ws

    if isinstance(raw.get("smallwebrtc"), dict):
        sw_raw = raw["smallwebrtc"]
        sw = dict(out.get("smallwebrtc") or {})
        if "enabled" in sw_raw:
            sw["enabled"] = bool(sw_raw["enabled"])
        found, val = _pick(sw_raw, "ice_servers", "iceServers")
        if found:
            sw["iceServers"] = [dict(x) for x in (val or [])]
        found, val = _pick(sw_raw, "internal_ice_servers", "internalIceServers")
        if found:
            sw["internalIceServers"] = [dict(x) for x in (val or [])]
        found, val = _pick(sw_raw, "secret_ref", "secretRef")
        if found:
            sw["secretRef"] = _opt_str(val)
        found, val = _pick(sw_raw, "ice_credentials_url", "iceCredentialsUrl")
        if found:
            sw["iceCredentialsUrl"] = _opt_str(val)
        found, val = _pick(sw_raw, "ice_provider", "iceProvider")
        if found:
            sw["iceProvider"] = _opt_str(val)
        out["smallwebrtc"] = sw

    if isinstance(raw.get("sip"), dict):
        sip_raw = raw["sip"]
        sip = dict(out.get("sip") or {})
        if "enabled" in sip_raw:
            sip["enabled"] = bool(sip_raw["enabled"])
        if "domain" in sip_raw:
            sip["domain"] = _opt_str(sip_raw["domain"])
        if "user" in sip_raw:
            sip["user"] = _opt_str(sip_raw["user"])
        if "transport" in sip_raw:
            sip["transport"] = str(sip_raw["transport"]).strip()
        found, val = _pick(sip_raw, "secret_ref", "secretRef")
        if found:
            sip["secretRef"] = _opt_str(val)
        found, val = _pick(sip_raw, "allow_session_overrides", "allowSessionOverrides")
        if found:
            sip["allowSessionOverrides"] = bool(val)
        out["sip"] = sip

    if isinstance(raw.get("moq"), dict):
        moq_raw = raw["moq"]
        moq = dict(out.get("moq") or {})
        if "enabled" in moq_raw:
            moq["enabled"] = bool(moq_raw["enabled"])
        found, val = _pick(moq_raw, "relay_url", "relayUrl")
        if found:
            moq["relayUrl"] = _opt_str(val)
        found, val = _pick(moq_raw, "internal_relay_url", "internalRelayUrl")
        if found:
            moq["internalRelayUrl"] = _opt_str(val)
        found, val = _pick(moq_raw, "verify_ssl", "verifySsl")
        if found:
            moq["verifySsl"] = bool(val)
        found, val = _pick(moq_raw, "allow_session_overrides", "allowSessionOverrides")
        if found:
            moq["allowSessionOverrides"] = bool(val)
        out["moq"] = moq

    found, val = _pick(raw, "transfer_allowlist", "transferAllowlist")
    if found:
        out["transferAllowlist"] = _as_str_list(val)

    return out


def peek_deploy_agent_name(path: Path) -> str | None:
    """Return ``agent_name`` from a `voiceplane.toml` file if present."""
    with path.open("rb") as f:
        raw: dict[str, Any] = tomllib.load(f)
    name = raw.get("agent_name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def load_deploy_toml(
    path: Path,
    existing_spec: dict[str, Any] | VoiceAgentSpec | None = None,
) -> LoadedDeployConfig:
    """Parse a `voiceplane.toml` file into ``LoadedDeployConfig(agent_name, VoiceAgentSpec)``.

    When ``existing_spec`` (from ``GET /v1/agents/{name}``) is supplied, fields and tables absent
    from ``voiceplane.toml`` (such as active ``canary``, ``observability``, ``nodeSelector``,
    ``tolerations``, ``command``, ``args``, ``runnerPort``, ``secretDigests``, ``rolloutNonce``,
    and ``transports.*``) are preserved rather than reset to model defaults.
    """
    with path.open("rb") as f:
        raw: dict[str, Any] = tomllib.load(f)

    agent_name = raw.get("agent_name")
    if not agent_name or not str(agent_name).strip():
        raise ValueError(f"{path.name} must define 'agent_name'")

    if isinstance(existing_spec, VoiceAgentSpec):
        merged: dict[str, Any] = copy.deepcopy(existing_spec.model_dump(mode="python"))
    elif isinstance(existing_spec, dict):
        merged = copy.deepcopy(existing_spec)
    else:
        merged = {}

    bot_code: str | None = None
    bot_path: Path | None = None
    if "bot_file" in raw and raw["bot_file"] is not None:
        bot_file_str = str(raw["bot_file"]).strip()
        if not bot_file_str:
            raise ValueError(f"{path.name} 'bot_file' must not be empty")
        candidate_path = Path(bot_file_str)
        if not candidate_path.is_absolute():
            candidate_path = (path.parent / candidate_path).resolve()
        if not candidate_path.is_file():
            raise ValueError(f"bot_file '{bot_file_str}' not found at {candidate_path}")
        bot_code = candidate_path.read_text(encoding="utf-8")
        if not bot_code.strip():
            raise ValueError(f"bot_file '{bot_file_str}' must not be empty")
        bot_path = candidate_path

    raw_image = raw.get("image")
    if raw_image is not None and str(raw_image).strip():
        merged["image"] = str(raw_image).strip()
    elif bot_code is not None:
        if not merged.get("image"):
            merged["image"] = ""
    elif not merged.get("image"):
        raise ValueError(f"{path.name} must define 'image' or 'bot_file'")

    found, val = _pick(raw, "image_pull_policy", "imagePullPolicy")
    if found:
        merged["imagePullPolicy"] = _opt_str(val)

    found, val = _pick(raw, "image_pull_secrets", "imagePullSecrets")
    if found:
        merged["imagePullSecrets"] = _as_str_list(val)

    found, val = _pick(raw, "secret_sets", "secret_refs", "secretRefs")
    if found:
        merged["secretRefs"] = _as_str_list(val)

    found, val = _pick(raw, "agent_profile", "agentProfile")
    if found:
        merged["agentProfile"] = str(val).strip()

    if "command" in raw:
        merged["command"] = _as_cmd_list(raw["command"])
    if "args" in raw:
        merged["args"] = _as_cmd_list(raw["args"])

    found, val = _pick(raw, "runner_port", "runnerPort")
    if found:
        merged["runnerPort"] = int(val)

    found, val = _pick(raw, "service_account_name", "serviceAccountName")
    if found:
        merged["serviceAccountName"] = _opt_str(val)

    if "resources" in raw:
        res_raw = raw["resources"]
        merged["resources"] = dict(res_raw) if isinstance(res_raw, dict) else res_raw

    found, val = _pick(raw, "node_selector", "nodeSelector")
    if found:
        if not isinstance(val, dict):
            raise ValueError("'node_selector' must be a table of string key/value pairs")
        merged["nodeSelector"] = {str(k): str(v) for k, v in val.items()}

    if "tolerations" in raw:
        tol_raw = raw["tolerations"]
        if not isinstance(tol_raw, list):
            raise ValueError("'tolerations' must be an array of tables")
        merged["tolerations"] = [dict(t) for t in tol_raw]

    if "env" in raw:
        env_raw = raw["env"]
        if isinstance(env_raw, dict):
            merged["env"] = [{"name": str(k), "value": str(v)} for k, v in env_raw.items()]
        elif isinstance(env_raw, list):
            merged["env"] = [dict(item) if isinstance(item, dict) else item for item in env_raw]
        else:
            raise ValueError("'env' must be a table of KEY = VALUE pairs")

    if isinstance(raw.get("scaling"), dict):
        merged["scaling"] = _overlay_scaling(dict(merged.get("scaling") or {}), raw["scaling"])

    if isinstance(raw.get("session"), dict):
        merged["session"] = _overlay_session(dict(merged.get("session") or {}), raw["session"])

    if isinstance(raw.get("observability"), dict):
        merged["observability"] = _overlay_observability(
            dict(merged.get("observability") or {}), raw["observability"]
        )

    if isinstance(raw.get("transports"), dict):
        merged["transports"] = _overlay_transports(
            dict(merged.get("transports") or {}), raw["transports"]
        )

    try:
        spec = VoiceAgentSpec.model_validate(merged)
    except ValidationError:
        if bot_code is not None and merged.get("image") == "":
            spec = VoiceAgentSpec.model_validate({**merged, "image": DEFAULT_RUNNER_IMAGE})
            object.__setattr__(spec, "image", "")
        else:
            raise

    return LoadedDeployConfig(
        str(agent_name).strip(),
        spec,
        bot_code=bot_code,
        bot_file=bot_path,
    )


def to_crd_manifest(
    agent_name: str, spec: VoiceAgentSpec, namespace: str = DEFAULT_AGENTS_NAMESPACE
) -> dict[str, Any]:
    spec_dict = spec.model_dump(mode="json", exclude_none=True)
    if not spec_dict.get("image"):
        spec_dict["image"] = DEFAULT_RUNNER_IMAGE
    return {
        "apiVersion": CRD_API_VERSION,
        "kind": CRD_KIND,
        "metadata": {"name": agent_name, "namespace": namespace},
        "spec": spec_dict,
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
    try:
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        return CLIConfig()
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"Failed to read CLI config file '{cfg_path}': {exc}") from exc
    return CLIConfig(
        gateway_url=_clean_str(raw.get("gateway_url")),
        token=_clean_str(raw.get("token")),
        public_api_key=_clean_str(raw.get("public_api_key")),
        namespace=_clean_str(raw.get("namespace")),
    )


def _toml_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def save_cli_config(cfg: CLIConfig, path: Path | None = None) -> Path:
    """Persist the CLI context file atomically with strict 0600 permissions."""
    cfg_path = cli_config_path(path)
    parent_existed = cfg_path.parent.exists()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    # Only chmod newly created config directories so VOICEPLANE_CONFIG=/tmp/vp.toml or
    # $HOME/vp.toml never alters permissions on /tmp or $HOME.
    if not parent_existed:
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
        with contextlib.suppress(AttributeError, NotImplementedError, OSError, TypeError):
            os.chmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, cfg_path)
        try:
            os.chmod(cfg_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError as exc:
            if os.name == "posix":
                warnings.warn(
                    f"Could not set 0600 permissions on CLI config '{cfg_path}': {exc}",
                    stacklevel=2,
                )
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return cfg_path
