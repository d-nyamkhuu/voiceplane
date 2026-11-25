"""Typer CLI for managing Voiceplane agents, secrets, and sessions on Kubernetes."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any

import httpx
import typer
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from voiceplane_common.constants import DEFAULT_AGENTS_NAMESPACE, TransportType
from voiceplane_common.crd import ScalingSpec, VoiceAgentSpec

from voiceplane_cli.config import (
    DEFAULT_DEPLOY_CONFIG,
    CLIConfig,
    cli_config_path,
    load_cli_config,
    load_deploy_toml,
    save_cli_config,
    to_crd_manifest,
)


class OutputFormat(StrEnum):
    RICH = "rich"
    PLAIN = "plain"
    JSON = "json"


app = typer.Typer(
    name="voiceplane",
    help="Deploy, scale, and operate self-hosted Voiceplane voice AI agents on Kubernetes.",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Authenticate with a Voiceplane gateway and manage local credentials.")
agent_app = typer.Typer(help="Inspect, scale, roll back, start, and view logs for deployed agents.")
secrets_app = typer.Typer(help="Manage cluster-local Kubernetes Secret sets and pull secrets.")
sessions_app = typer.Typer(help="Inspect and control active/historical agent sessions.")
keys_app = typer.Typer(help="Create, list, and revoke public/private API keys.")
projects_app = typer.Typer(help="Manage multi-tenant projects (Kubernetes namespaces) and context.")
webhooks_app = typer.Typer(help="Manage HMAC-signed outbound event webhooks.")
audit_app = typer.Typer(help="Inspect and export immutable SOC 2 / HIPAA audit logs.")

app.add_typer(auth_app, name="auth")
app.add_typer(agent_app, name="agent")
app.add_typer(secrets_app, name="secrets")
app.add_typer(sessions_app, name="sessions")
app.add_typer(keys_app, name="keys")
app.add_typer(projects_app, name="projects")
app.add_typer(webhooks_app, name="webhooks")
app.add_typer(audit_app, name="audit")

console = Console()
err_console = Console(stderr=True)

DEFAULT_NAMESPACE = DEFAULT_AGENTS_NAMESPACE
DEFAULT_GATEWAY_URL = "http://localhost:8000"

# Set by the root callback from CLI flags -> env vars -> local config file -> defaults.
_gateway_base = DEFAULT_GATEWAY_URL
_output_format = OutputFormat.RICH
_cli_config = CLIConfig()

# CSI/OSC/other ESC sequences, then any remaining C0/C1 control characters except tab.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL / ST
    r"|\x1b[PX^_][^\x1b]*\x1b\\"  # DCS/SOS/PM/APC ... ST
    r"|\x1b[@-Z\\-_]"  # 2-byte ESC sequences
    r"|\x9b[0-?]*[ -/]*[@-~]"  # 8-bit CSI
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")


def _resolve_gateway_url(flag_value: str | None, cfg: CLIConfig) -> str:
    raw = flag_value or os.getenv("VOICEPLANE_URL") or cfg.gateway_url or DEFAULT_GATEWAY_URL
    return raw.rstrip("/")


@app.callback()
def _root(
    gateway_url: str | None = typer.Option(
        None,
        "--gateway-url",
        help="Gateway base URL (overrides VOICEPLANE_URL and saved config).",
    ),
    output: OutputFormat = typer.Option(
        OutputFormat.RICH,
        "--output",
        "-o",
        envvar="VOICEPLANE_OUTPUT",
        help="Output format: rich, plain, or json.",
    ),
) -> None:
    global _gateway_base, _output_format, _cli_config
    _cli_config = load_cli_config()
    _gateway_base = _resolve_gateway_url(gateway_url, _cli_config)
    _output_format = output


def sanitize_terminal_text(value: object) -> str:
    """Strip terminal escape sequences and control characters from untrusted server data."""
    text = "" if value is None else str(value)
    text = _ANSI_ESCAPE_RE.sub("", text)
    return _CONTROL_RE.sub("", text)


def _safe(value: object) -> str:
    """Untrusted value for interpolation into a Rich markup string."""
    return escape(sanitize_terminal_text(value))


def _cell(value: object) -> Text:
    """Table cell for untrusted data: no Rich markup interpretation, no control characters."""
    return Text(sanitize_terminal_text(value))


def _emit_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")


def _emit_message(plain_text: str, rich_markup: str | None = None, *, data: Any = None) -> None:
    if _output_format == OutputFormat.JSON:
        _emit_json(data if data is not None else {"message": plain_text})
        return
    if _output_format == OutputFormat.PLAIN:
        sys.stdout.write(sanitize_terminal_text(plain_text) + "\n")
        return
    console.print(rich_markup if rich_markup is not None else _safe(plain_text))


def _print_table(
    title: str,
    columns: Iterable[str],
    rows: Iterable[Iterable[object]],
    *,
    raw_data: Any = None,
) -> None:
    """Render untrusted server rows as JSON, plain TSV, or a Rich table."""
    if _output_format == OutputFormat.JSON:
        _emit_json(raw_data if raw_data is not None else [list(r) for r in rows])
        return
    cols = list(columns)
    materialized = [list(r) for r in rows]
    if _output_format == OutputFormat.PLAIN:
        sys.stdout.write("\t".join(cols) + "\n")
        for row in materialized:
            sys.stdout.write("\t".join(sanitize_terminal_text(v) for v in row) + "\n")
        return
    table = Table(title=title)
    for col in cols:
        table.add_column(col)
    for row in materialized:
        table.add_row(*(_cell(v) for v in row))
    console.print(table)


def _print_kv(title: str, pairs: Iterable[tuple[str, object]], *, raw_data: Any = None) -> None:
    """Render key/value details as JSON, plain key=value lines, or a Rich table."""
    if _output_format == OutputFormat.JSON:
        _emit_json(raw_data if raw_data is not None else dict(pairs))
        return
    items = list(pairs)
    if _output_format == OutputFormat.PLAIN:
        for k, v in items:
            sys.stdout.write(f"{k}\t{sanitize_terminal_text(v)}\n")
        return
    table = Table(title=title, show_header=False)
    table.add_column("Field", style="bold")
    table.add_column("Value")
    for k, v in items:
        table.add_row(k, _cell(v))
    console.print(table)


def _print_untrusted(line: object) -> None:
    """Print one line of untrusted text (pod logs) verbatim: no markup, emoji or highlighting."""
    text = sanitize_terminal_text(line)
    if _output_format == OutputFormat.PLAIN:
        sys.stdout.write(text + "\n")
        return
    console.print(text, markup=False, highlight=False, emoji=False, soft_wrap=True)


def _default_namespace() -> str:
    return os.getenv("VOICEPLANE_NAMESPACE") or _cli_config.namespace or DEFAULT_NAMESPACE


def _configured_namespace(namespace: str | None) -> str | None:
    return namespace or os.getenv("VOICEPLANE_NAMESPACE") or _cli_config.namespace


def _ns_params(namespace: str | None) -> dict[str, str]:
    ns = _configured_namespace(namespace)
    return {"namespace": ns} if ns else {}


def _auth_headers(*, public: bool = False) -> dict[str, str]:
    if public:
        key = (
            os.getenv("VOICEPLANE_PUBLIC_API_KEY")
            or _cli_config.public_api_key
            or os.getenv("VOICEPLANE_PRIVATE_API_KEY")
            or _cli_config.token
            or ""
        )
    else:
        key = os.getenv("VOICEPLANE_PRIVATE_API_KEY") or _cli_config.token or ""
    return {"Authorization": f"Bearer {key}"} if key else {}


def _extract_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = body.get("detail") or body.get("error")
            if detail:
                return str(detail)
    except Exception:
        pass
    return resp.text.strip() or f"HTTP {resp.status_code}"


def _api(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any = None,
    public: bool = False,
    timeout: float = 10.0,
) -> httpx.Response:
    """Call the gateway with the CLI's auth header and exit cleanly (code 1) on API errors."""
    kwargs: dict[str, Any] = {"headers": _auth_headers(public=public), "timeout": timeout}
    if params:
        kwargs["params"] = params
    if json is not None:
        kwargs["json"] = json
    try:
        resp = getattr(httpx, method)(f"{_gateway_base}{path}", **kwargs)
        resp.raise_for_status()
        return resp
    except httpx.HTTPStatusError as exc:
        detail = sanitize_terminal_text(_extract_error_detail(exc.response))
        err_console.print(f"[red]API error ({exc.response.status_code}):[/red] {escape(detail)}")
        raise typer.Exit(1) from exc
    except httpx.HTTPError as exc:
        err_console.print(f"[red]Request failed:[/red] {escape(sanitize_terminal_text(exc))}")
        raise typer.Exit(1) from exc


def _read_secret_value(key: str, *, allow_stdin: bool) -> str:
    """Read a secret value without putting it on argv: stdin when piped, else a hidden prompt."""
    if allow_stdin and not sys.stdin.isatty():
        return sys.stdin.read().rstrip("\r\n")
    return typer.prompt(f"Value for {key}", hide_input=True)


def _read_credential(label: str, *, use_stdin: bool) -> str:
    if use_stdin or not sys.stdin.isatty():
        value = sys.stdin.read().strip()
    else:
        value = typer.prompt(label, hide_input=True).strip()
    if not value:
        raise typer.BadParameter(f"{label} must not be empty")
    return value


def _extract_session_cookie(resp: httpx.Response) -> str | None:
    cookies = getattr(resp, "cookies", None)
    if cookies:
        for name in ("__Host-voiceplane_session", "voiceplane_session"):
            val = cookies.get(name)
            if val:
                return str(val)
        for name, val in cookies.items():
            if name.endswith("voiceplane_session") and val:
                return str(val)
    headers = getattr(resp, "headers", None)
    if headers:
        raw_cookie = headers.get("set-cookie", "")
        match = re.search(r"(?:__Host-)?voiceplane_session=([^;,\s]+)", raw_cookie)
        if match:
            return match.group(1)
    return None


def _parse_env_lines(raw_text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" in stripped:
            k, v = stripped.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")
    return parsed


# ---------- Authentication & Local Context ----------


@auth_app.command("login")
def auth_login(
    email: str | None = typer.Option(None, "--email", "-e", help="Account email address"),
    password_stdin: bool = typer.Option(
        False, "--password-stdin", help="Read password from stdin instead of prompting"
    ),
    token_stdin: bool = typer.Option(
        False, "--token-stdin", help="Store an existing bearer token or private API key from stdin"
    ),
) -> None:
    """Authenticate with the Voiceplane gateway and save credentials to local config."""
    global _cli_config
    if token_stdin:
        token = _read_credential("Token / API key", use_stdin=True)
        cfg = load_cli_config()
        cfg.gateway_url = _gateway_base
        cfg.token = token
        cfg_path = save_cli_config(cfg)
        _cli_config = cfg
        _emit_message(
            f"Saved token for {_gateway_base} in {cfg_path}",
            f"[green]Saved credentials for {_safe(_gateway_base)}[/green] ({_safe(cfg_path)})",
            data={"gatewayUrl": _gateway_base, "configPath": str(cfg_path), "authenticated": True},
        )
        return

    acct_email = (email or typer.prompt("Email")).strip()
    if not acct_email:
        raise typer.BadParameter("Email must not be empty")
    password = _read_credential("Password", use_stdin=password_stdin)

    resp = _api("post", "/auth/login", json={"email": acct_email, "password": password})
    token = _extract_session_cookie(resp)
    if not token:
        err_console.print("[red]Login succeeded but gateway did not return a session cookie.[/red]")
        raise typer.Exit(1)

    user = (resp.json() or {}).get("user") or {}
    cfg = load_cli_config()
    cfg.gateway_url = _gateway_base
    cfg.token = token
    cfg_path = save_cli_config(cfg)
    _cli_config = cfg
    _emit_message(
        f"Logged in as {user.get('email', acct_email)} ({user.get('role', 'user')}) at "
        f"{_gateway_base}",
        f"[green]Logged in as {_safe(user.get('email', acct_email))}[/green] "
        f"(role={_safe(user.get('role', 'user'))}, config={_safe(cfg_path)})",
        data={
            "gatewayUrl": _gateway_base,
            "configPath": str(cfg_path),
            "user": user,
        },
    )


def _save_credential_cmd(*, public: bool, stdin: bool, verify: bool) -> None:
    global _cli_config
    label = "Public API key" if public else "Token or private API key"
    secret = _read_credential(label, use_stdin=stdin)
    cfg = load_cli_config()
    cfg.gateway_url = _gateway_base
    if public:
        cfg.public_api_key = secret
    else:
        cfg.token = secret
    cfg_path = save_cli_config(cfg)
    _cli_config = cfg

    me_data: dict[str, Any] | None = None
    if verify and not public:
        me_data = _api("get", "/auth/me").json()

    kind = "public API key" if public else "token/key"
    _emit_message(
        f"Saved {kind} for {_gateway_base} in {cfg_path}",
        f"[green]Saved {kind} for {_safe(_gateway_base)}[/green] ({_safe(cfg_path)})",
        data={
            "gatewayUrl": _gateway_base,
            "configPath": str(cfg_path),
            "keyType": "public" if public else "private",
            **({"me": me_data} if me_data else {}),
        },
    )


@auth_app.command("use-token")
def auth_use_token(
    stdin: bool = typer.Option(False, "--stdin", help="Read bearer token from stdin"),
    verify: bool = typer.Option(False, "--verify", help="Verify token against /auth/me"),
) -> None:
    """Save a session JWT or private API key into local CLI config (0600)."""
    _save_credential_cmd(public=False, stdin=stdin, verify=verify)


@auth_app.command("use-key")
def auth_use_key(
    public: bool = typer.Option(
        False, "--public", help="Store as public API key (used by `agent start`)"
    ),
    stdin: bool = typer.Option(False, "--stdin", help="Read API key from stdin"),
    verify: bool = typer.Option(False, "--verify", help="Verify private key against /auth/me"),
) -> None:
    """Save a private or public API key into local CLI config (0600)."""
    _save_credential_cmd(public=public, stdin=stdin, verify=verify)


@auth_app.command("whoami")
def auth_whoami() -> None:
    """Show the currently authenticated identity and active CLI context."""
    data = _api("get", "/auth/me").json()
    user = data.get("user") or {}
    payload = {
        **data,
        "gatewayUrl": _gateway_base,
        "activeNamespace": _default_namespace(),
        "configPath": str(cli_config_path()),
    }
    _print_kv(
        "Voiceplane Identity",
        (
            ("Email", user.get("email", "-")),
            ("Name", user.get("name", "-")),
            ("Role", user.get("role", "-")),
            ("Auth Type", user.get("authType", "-")),
            ("Allowed Namespaces", ", ".join(user.get("allowedNamespaces") or []) or "-"),
            ("Active Namespace", _default_namespace()),
            ("Gateway URL", _gateway_base),
        ),
        raw_data=payload,
    )


@auth_app.command("logout")
def auth_logout(
    all_keys: bool = typer.Option(
        False, "--all", help="Also clear any saved public API key from local config"
    ),
) -> None:
    """Revoke the active session on the gateway and clear saved local credentials."""
    global _cli_config
    if _auth_headers():
        _api("post", "/auth/logout")
    cfg = load_cli_config()
    cfg.token = None
    if all_keys:
        cfg.public_api_key = None
    cfg_path = save_cli_config(cfg)
    _cli_config = cfg
    _emit_message(
        f"Logged out and cleared credentials in {cfg_path}",
        f"[yellow]Logged out and cleared local credentials[/yellow] ({_safe(cfg_path)})",
        data={"loggedOut": True, "configPath": str(cfg_path)},
    )


# ---------- Init & Deploy ----------


@app.command()
def init(
    name: str = typer.Option("my-voice-agent", prompt="Agent name"),
    image: str = typer.Option("voiceplane/example-livekit-agent:dev", prompt="Container image"),
    min_agents: int = typer.Option(1, help="Pre-warmed idle pods"),
    max_agents: int = typer.Option(10, help="Max concurrent pods"),
    output: Path = typer.Option(DEFAULT_DEPLOY_CONFIG, help="Output config path"),
) -> None:
    """Scaffold a Voiceplane `voiceplane.toml` deployment file."""
    content = f'''agent_name = "{name}"
image = "{image}"
agent_profile = "agent-1x"
# secret_sets = ["my-agent-secrets"]
# image_pull_secrets = ["my-registry-creds"]

[scaling]
min_agents = {min_agents}
max_agents = {max_agents}
cooldown_seconds = 300
reuse_policy = "Never"

[session]
max_session_duration = 3600
idle_timeout_seconds = 300

[transports]
default = "livekit"
'''
    output.write_text(content, encoding="utf-8")
    _emit_message(
        f"Created {output}",
        f"[green]Created {_safe(output)}[/green]",
        data={"path": str(output), "agentName": name, "image": image},
    )


@app.command()
def deploy(
    config_file: Path = typer.Option(DEFAULT_DEPLOY_CONFIG, "-f", "--file"),
    agent_name: str | None = typer.Option(None, "--name", help="Override agent name"),
    image: str | None = typer.Option(None, "--image", help="Override container image"),
    min_agents: int | None = typer.Option(None, "--min-agents"),
    max_agents: int | None = typer.Option(None, "--max-agents"),
    profile: str | None = typer.Option(None, "--profile"),
    secret_set: list[str] | None = typer.Option(
        None, "--secrets", help="Attach a cluster-local Secret set (repeatable)"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    note: str = typer.Option("", "--note", help="Revision note recorded in deploy history"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print VoiceAgent CRD YAML only"),
    force: bool = typer.Option(
        False, "--force", help="Force deployment without interactive confirmation"
    ),
) -> None:
    """Deploy or update a VoiceAgent from voiceplane.toml or CLI flags."""
    if config_file.exists():
        try:
            name, spec = load_deploy_toml(config_file)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--file") from exc
    else:
        if not agent_name or not image:
            err_console.print(
                f"[red]Provide {escape(str(config_file))} or both --name and --image[/red]"
            )
            raise typer.Exit(2)
        name = agent_name
        spec = VoiceAgentSpec(image=image)

    if agent_name:
        name = agent_name
    if image:
        spec.image = image
    if profile:
        spec.agentProfile = profile
    for sec in secret_set or []:
        if sec and sec not in spec.secretRefs:
            spec.secretRefs.append(sec)
    if min_agents is not None or max_agents is not None:
        spec.scaling = ScalingSpec(
            minAgents=min_agents if min_agents is not None else spec.scaling.minAgents,
            maxAgents=max_agents if max_agents is not None else spec.scaling.maxAgents,
            cooldownSeconds=spec.scaling.cooldownSeconds,
            reusePolicy=spec.scaling.reusePolicy,
            coldStartTimeoutSeconds=spec.scaling.coldStartTimeoutSeconds,
        )

    target_ns = _configured_namespace(namespace)
    if dry_run:
        manifest = to_crd_manifest(name, spec, namespace=target_ns or DEFAULT_NAMESPACE)
        if _output_format == OutputFormat.JSON:
            _emit_json(manifest)
        else:
            sys.stdout.write(yaml.safe_dump(manifest, sort_keys=False))
        return

    body: dict[str, object] = {"name": name, "spec": spec.model_dump(mode="json")}
    if target_ns:
        body["namespace"] = target_ns
    effective_note = note.strip() or ("Forced deploy via CLI" if force else "")
    if effective_note:
        body["note"] = effective_note
    data = _api("post", "/v1/agents", json=body, timeout=15.0).json()
    _emit_message(
        f"Deployed agent '{data['name']}' (ns={data['namespace']}, revision={data['revision']}, "
        f"min={data['spec']['scaling']['minAgents']}, max={data['spec']['scaling']['maxAgents']})",
        f"[green]Deployed agent '{_safe(data['name'])}'[/green] "
        f"(ns={_safe(data['namespace'])}, revision={_safe(data['revision'])}, "
        f"min={data['spec']['scaling']['minAgents']}, "
        f"max={data['spec']['scaling']['maxAgents']})",
        data=data,
    )


# ---------- Agents ----------


@agent_app.command("list")
def agent_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List deployed VoiceAgent resources and warm/active pool counts."""
    items = _api("get", "/v1/agents", params=_ns_params(namespace)).json()
    _print_table(
        "Voiceplane Agents",
        ("Name", "Phase", "Revision", "Warm", "Active", "Draining", "Min/Max", "Image"),
        (
            (
                item["name"],
                item["phase"],
                item["revision"],
                item["counts"]["warm"],
                item["counts"]["active"],
                item["counts"]["draining"],
                f"{item['spec']['scaling']['minAgents']}/{item['spec']['scaling']['maxAgents']}",
                item["spec"]["image"],
            )
            for item in items
        ),
        raw_data=items,
    )


@agent_app.command("status")
def agent_status(
    name: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Show phase, revision, pod pool counts, and canary state for an agent."""
    item = _api("get", f"/v1/agents/{name}", params=_ns_params(namespace)).json()
    counts = item.get("counts") or {}
    spec = item.get("spec") or {}
    scaling = spec.get("scaling") or {}
    canary = spec.get("canary")
    canary_summary = (
        f"active (rev={canary.get('revision')}, weight={canary.get('weight')}%, "
        f"image={canary.get('image')})"
        if isinstance(canary, dict) and (canary.get("weight") or 0) > 0
        else "inactive"
    )
    _print_kv(
        f"Agent: {sanitize_terminal_text(item.get('name', name))}",
        (
            ("Name", item.get("name", name)),
            ("Namespace", item.get("namespace", "-")),
            ("Phase", item.get("phase", "-")),
            ("Revision", item.get("revision", "-")),
            ("Image", spec.get("image", "-")),
            ("Profile", spec.get("agentProfile", "-")),
            ("Scaling (min/max)", f"{scaling.get('minAgents', 0)}/{scaling.get('maxAgents', 0)}"),
            (
                "Pods",
                f"warm={counts.get('warm', 0)} active={counts.get('active', 0)} "
                f"pending={counts.get('pending', 0)} draining={counts.get('draining', 0)} "
                f"total={counts.get('total', 0)}",
            ),
            ("Canary", canary_summary),
        ),
        raw_data=item,
    )


@agent_app.command("revisions")
def agent_revisions(
    name: str,
    limit: int = typer.Option(20, "--limit", min=1, max=200),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """List deployment revision history for an agent."""
    params: dict[str, Any] = {"limit": limit, **_ns_params(namespace)}
    rows = _api("get", f"/v1/agents/{name}/revisions", params=params).json()
    _print_table(
        f"Revisions: {sanitize_terminal_text(name)}",
        ("#", "Revision", "State", "Image", "Created By", "Created At", "Note"),
        (
            (
                r.get("revisionNumber", "-"),
                r.get("revision", "-"),
                "current"
                if r.get("isCurrent")
                else ("canary" if r.get("isCanary") else "-"),
                r.get("image", "-"),
                r.get("createdBy", "-"),
                r.get("createdAt", "-"),
                r.get("note", ""),
            )
            for r in rows
        ),
        raw_data=rows,
    )


@agent_app.command("rollback")
def agent_rollback(
    name: str,
    revision: str = typer.Option(..., "--revision", "-r", help="Target revision hash to restore"),
    note: str = typer.Option("", "--note", help="Optional audit/rollback note"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Roll an agent back to a previous deployment revision."""
    data = _api(
        "post",
        f"/v1/agents/{name}/rollback",
        params=_ns_params(namespace),
        json={"revision": revision, "note": note},
        timeout=15.0,
    ).json()
    _emit_message(
        f"Rolled back '{data['name']}' to revision {data['revision']}",
        f"[green]Rolled back '{_safe(data['name'])}'[/green] -> revision {_safe(data['revision'])}",
        data=data,
    )


@agent_app.command("scale")
def agent_scale(
    name: str,
    min_agents: int = typer.Option(..., "--min-agents"),
    max_agents: int = typer.Option(..., "--max-agents"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Update minAgents (warm buffer) and maxAgents ceiling live."""
    data = _api(
        "patch",
        f"/v1/agents/{name}/scale",
        params=_ns_params(namespace),
        json={"minAgents": min_agents, "maxAgents": max_agents},
    ).json()
    _emit_message(
        f"Scaled '{name}' -> minAgents={min_agents}, maxAgents={max_agents}",
        f"[green]Scaled '{_safe(name)}' -> minAgents={min_agents}, maxAgents={max_agents}[/green]",
        data=data,
    )


@agent_app.command("start")
def agent_start(
    name: str,
    transport: TransportType = typer.Option(TransportType.LIVEKIT, "--transport"),
    body_json: str = typer.Option("{}", "--body"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Start an on-demand session via POST /v1/public/{agent}/start."""
    try:
        parsed_body = json.loads(body_json)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"Invalid JSON for --body: {exc}") from exc
    payload: dict[str, object] = {
        "transport": transport.value,
        "createLiveKitRoom": transport == TransportType.LIVEKIT,
        "createDailyRoom": transport == TransportType.DAILY,
        "body": parsed_body,
    }
    data = _api(
        "post",
        f"/v1/public/{name}/start",
        params=_ns_params(namespace),
        json=payload,
        public=True,
        timeout=65.0,
    ).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
    elif _output_format == OutputFormat.PLAIN:
        _print_kv("Session", ((k, v) for k, v in data.items()), raw_data=data)
    else:
        console.print_json(data=data)


@agent_app.command("logs")
def agent_logs(
    pod_name: str | None = typer.Argument(None, help="Pod name to stream logs from"),
    pod: str | None = typer.Option(None, "--pod", "-p", help="Explicit pod name"),
    agent: str | None = typer.Option(
        None, "--agent", "-a", help="Select a running pod for this agent automatically"
    ),
    tail: int = typer.Option(200, "--tail", min=1, max=5000),
    follow: bool = typer.Option(False, "-f", "--follow"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Stream logs from an agent pod (by pod name, --pod, or --agent)."""
    target_pod = pod or pod_name
    if not target_pod and agent:
        pods = _api("get", f"/v1/agents/{agent}/pods", params=_ns_params(namespace)).json()
        if not pods:
            err_console.print(f"[red]No pods found for agent '{_safe(agent)}'.[/red]")
            raise typer.Exit(1)
        # Prefer active, then warm, then any pod.
        order = {"active": 0, "warm": 1, "draining": 2, "pending": 3}
        pods.sort(key=lambda p: order.get(str(p.get("state", "")), 9))
        target_pod = str(pods[0]["name"])
    if not target_pod:
        raise typer.BadParameter("Provide a pod name, --pod, or --agent")

    params = {"tail": tail, "follow": str(follow).lower(), **_ns_params(namespace)}
    collected: list[str] = []
    try:
        with httpx.stream(
            "GET",
            f"{_gateway_base}/v1/pods/{target_pod}/logs",
            headers=_auth_headers(),
            params=params,
            timeout=None,
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if _output_format == OutputFormat.JSON:
                    collected.append(sanitize_terminal_text(line))
                else:
                    _print_untrusted(line)
    except httpx.HTTPStatusError as exc:
        detail = sanitize_terminal_text(_extract_error_detail(exc.response))
        err_console.print(f"[red]API error ({exc.response.status_code}):[/red] {escape(detail)}")
        raise typer.Exit(1) from exc
    except httpx.HTTPError as exc:
        err_console.print(f"[red]Request failed:[/red] {escape(sanitize_terminal_text(exc))}")
        raise typer.Exit(1) from exc
    if _output_format == OutputFormat.JSON:
        _emit_json({"pod": target_pod, "lines": collected})


@agent_app.command("delete")
def agent_delete(
    name: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Delete a VoiceAgent deployment."""
    data = _api("delete", f"/v1/agents/{name}", params=_ns_params(namespace)).json()
    _emit_message(
        f"Deleted agent '{name}'",
        f"[yellow]Deleted agent '{_safe(name)}'[/yellow]",
        data={"name": name, **data},
    )


# ---------- Secrets ----------


@secrets_app.command("list")
def secrets_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List cluster-local Secret sets and image pull secrets."""
    items = _api("get", "/v1/secrets", params=_ns_params(namespace)).json()
    _print_table(
        "Cluster-Local Secrets",
        ("Name", "Namespace", "Type", "Keys"),
        (
            (s["name"], s.get("namespace", "-"), s["type"], ", ".join(s["keys"]))
            for s in items
        ),
        raw_data=items,
    )


@secrets_app.command("set")
def secrets_set(
    name: str,
    keys: list[str] = typer.Argument(
        None,
        help="Secret KEY names. Values are read from stdin (single key, piped) or a hidden prompt.",
    ),
    env_file: str | None = typer.Option(
        None,
        "--file",
        "--env-file",
        help="Load KEY=VALUE pairs from a .env file (or '-' to read .env lines from stdin)",
    ),
    from_file: list[str] = typer.Option(
        None, "--from-file", help="KEY=PATH: read the value of KEY from a file (repeatable)"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Create or update a cluster-local Kubernetes Secret set."""
    keys = keys or []
    if any("=" in k for k in keys):
        raise typer.BadParameter(
            "Pass only KEY names; values on the command line leak into shell history and the "
            "process list. Enter the value at the prompt, pipe it on stdin, or use --file / "
            "--from-file.",
            param_hint="KEYS",
        )
    data: dict[str, str] = {}
    if env_file is not None:
        if env_file == "-":
            data.update(_parse_env_lines(sys.stdin.read()))
        else:
            env_path = Path(env_file)
            if not env_path.exists():
                raise typer.BadParameter(f"File not found: {env_file}")
            data.update(_parse_env_lines(env_path.read_text(encoding="utf-8")))
    for spec in from_file or []:
        if "=" not in spec:
            raise typer.BadParameter(f"Expected KEY=PATH for --from-file, got: {spec}")
        k, path = spec.split("=", 1)
        data[k.strip()] = Path(path).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
    for k in keys:
        data[k] = _read_secret_value(k, allow_stdin=len(keys) == 1)
    if not data:
        raise typer.BadParameter("No secret values given (KEY, --from-file or --file)")

    res = _api(
        "post", "/v1/secrets", params=_ns_params(namespace), json={"name": name, "data": data}
    ).json()
    _emit_message(
        f"Updated secret set '{name}' ({len(data)} keys)",
        f"[green]Updated secret set '{escape(name)}' ({len(data)} keys)[/green]",
        data=res,
    )


@secrets_app.command("unset")
def secrets_unset(
    name: str,
    key: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Remove a single key from a cluster-local Kubernetes Secret set."""
    data = _api("delete", f"/v1/secrets/{name}/keys/{key}", params=_ns_params(namespace)).json()
    _emit_message(
        f"Removed key '{key}' from secret set '{name}'",
        f"[yellow]Removed key '{_safe(key)}' from secret set '{_safe(name)}'[/yellow]",
        data={"name": name, "key": key, **data},
    )


@secrets_app.command("delete")
def secrets_delete(
    name: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Delete a cluster-local Kubernetes Secret set."""
    data = _api("delete", f"/v1/secrets/{name}", params=_ns_params(namespace)).json()
    _emit_message(
        f"Deleted secret set '{name}'",
        f"[yellow]Deleted secret set '{_safe(name)}'[/yellow]",
        data={"name": name, **data},
    )


@secrets_app.command("image-pull-secret")
def secrets_image_pull(
    name: str,
    server: str = typer.Option(..., "--server"),
    username: str = typer.Option(..., "--username"),
    password_stdin: bool = typer.Option(
        False, "--password-stdin", help="Read the password from stdin (otherwise prompted)"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Create or update a Kubernetes dockerconfigjson image pull secret."""
    if password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    else:
        password = typer.prompt("Registry password", hide_input=True)
    res = _api(
        "post",
        "/v1/secrets/image-pull",
        params=_ns_params(namespace),
        json={"name": name, "server": server, "username": username, "password": password},
    ).json()
    _emit_message(
        f"Updated image pull secret '{name}' for {server}",
        f"[green]Updated image pull secret '{escape(name)}' for {escape(server)}[/green]",
        data=res,
    )


# ---------- Sessions ----------


@sessions_app.command("list")
def sessions_list(
    agent: str | None = typer.Option(None, "--agent"),
    status: str | None = typer.Option(None, "--status"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """List active and historical agent sessions."""
    params: dict[str, Any] = {
        "limit": limit,
        **{k: v for k, v in {"agent": agent, "status": status}.items() if v},
        **_ns_params(namespace),
    }
    items = _api("get", "/v1/sessions", params=params).json()
    _print_table(
        "Agent Sessions",
        ("Session ID", "Agent", "Transport", "Status", "Pod", "Duration (ms)"),
        (
            (
                s["sessionId"][:12],
                s["agentName"],
                s["transport"],
                s["status"],
                s["podName"],
                s["durationMs"] or "-",
            )
            for s in items
        ),
        raw_data=items,
    )


@sessions_app.command("get")
def sessions_get(
    session_id: str,
    timeline: bool = typer.Option(
        False, "--timeline", help="Include session timeline summary and events"
    ),
) -> None:
    """Inspect a single session record (and optionally its call timeline)."""
    if timeline:
        data = _api("get", f"/v1/sessions/{session_id}/timeline").json()
        session = data.get("session") or {}
        events = data.get("events") or []
        summary = data.get("summary") or {}
        if _output_format == OutputFormat.JSON:
            _emit_json(data)
            return
        _print_kv(
            f"Session: {sanitize_terminal_text(session_id)}",
            (
                ("Session ID", session.get("sessionId", session_id)),
                ("Agent", session.get("agentName", "-")),
                ("Namespace", session.get("namespace", "-")),
                ("Status", session.get("status", "-")),
                ("Transport", session.get("transport", "-")),
                ("Duration (ms)", session.get("durationMs") or "-"),
                ("Total Events", len(events)),
                ("Turns", summary.get("totalTurns", summary.get("turns", "-"))),
            ),
            raw_data=data,
        )
        if events:
            _print_table(
                "Timeline Events",
                ("Timestamp", "Type", "Role", "Summary"),
                (
                    (
                        e.get("timestamp", "-"),
                        e.get("eventType", e.get("type", "-")),
                        e.get("role", "-"),
                        e.get("text") or e.get("toolName") or e.get("summary") or "",
                    )
                    for e in events
                ),
                raw_data=events,
            )
        return

    s = _api("get", f"/v1/sessions/{session_id}").json()
    _print_kv(
        f"Session: {sanitize_terminal_text(s.get('sessionId', session_id))}",
        (
            ("Session ID", s.get("sessionId", session_id)),
            ("Agent", s.get("agentName", "-")),
            ("Namespace", s.get("namespace", "-")),
            ("Transport", s.get("transport", "-")),
            ("Status", s.get("status", "-")),
            ("Pod", s.get("podName", "-")),
            ("Revision", s.get("revision", "-")),
            ("Started At", s.get("startedAt", "-")),
            ("Ended At", s.get("endedAt") or "-"),
            ("Duration (ms)", s.get("durationMs") or "-"),
            ("Exit Reason", s.get("exitReason") or "-"),
        ),
        raw_data=s,
    )


@sessions_app.command("stop")
def sessions_stop(session_id: str) -> None:
    """Gracefully terminate an active session."""
    data = _api("post", f"/v1/sessions/{session_id}/stop").json()
    _emit_message(
        f"Stopped session {session_id}",
        f"[yellow]Stopped session {_safe(session_id)}[/yellow]",
        data={"sessionId": session_id, **data},
    )


# ---------- API Keys ----------


@keys_app.command("list")
def keys_list() -> None:
    """List created API keys."""
    items = _api("get", "/v1/api-keys").json()
    _print_table(
        "API Keys",
        ("ID", "Name", "Type", "Prefix", "Role", "Status"),
        (
            (
                k["id"][:12],
                k["name"],
                k["keyType"],
                f"{k['keyPrefix']}...",
                k["role"],
                "revoked" if k["isRevoked"] else "active",
            )
            for k in items
        ),
        raw_data=items,
    )


@keys_app.command("create")
def keys_create(
    name: str,
    key_type: str = typer.Option("public", "--type", help="public or private"),
    role: str = typer.Option("operator", "--role", help="viewer, operator, or admin"),
    namespaces: str | None = typer.Option(
        None,
        "--namespaces",
        help=(
            "Comma-separated namespaces the key may act in. Defaults to the current namespace "
            "($VOICEPLANE_NAMESPACE, selected project, or voiceplane-agents). Pass '*' explicitly "
            "for all namespaces."
        ),
    ),
    expires_in_days: int | None = typer.Option(None, "--expires-days"),
) -> None:
    """Create a new API key (printed once)."""
    raw = namespaces if namespaces is not None else _default_namespace()
    allowed = [ns.strip() for ns in raw.split(",") if ns.strip()] or [_default_namespace()]
    data = _api(
        "post",
        "/v1/api-keys",
        json={
            "name": name,
            "keyType": key_type,
            "role": role,
            "allowedNamespaces": allowed,
            "expiresInDays": expires_in_days,
        },
    ).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
        return
    if _output_format == OutputFormat.PLAIN:
        sys.stdout.write(f"{sanitize_terminal_text(data['key'])}\n")
        return
    console.print(
        f"[green]Created {_safe(data['keyType'])} API key '{_safe(data['name'])}'[/green]"
    )
    console.print(f"[bold yellow]Key (shown once):[/bold yellow] {_safe(data['key'])}")


@keys_app.command("revoke")
def keys_revoke(key_id: str) -> None:
    """Revoke an API key by ID."""
    data = _api("delete", f"/v1/api-keys/{key_id}").json()
    _emit_message(
        f"Revoked API key {key_id}",
        f"[yellow]Revoked API key {_safe(key_id)}[/yellow]",
        data={"id": key_id, **data},
    )


# ---------- Multi-Tenant Projects ----------


@projects_app.command("list")
def projects_list() -> None:
    """List multi-tenant projects and Kubernetes namespaces."""
    items = _api("get", "/v1/projects").json()
    active_ns = _default_namespace()
    _print_table(
        "Multi-Tenant Projects",
        ("Active", "ID", "Name", "Namespace", "Description"),
        (
            (
                "*" if p["namespace"] == active_ns else "",
                p["id"][:12],
                p["name"],
                p["namespace"],
                p.get("description", ""),
            )
            for p in items
        ),
        raw_data=items,
    )


@projects_app.command("create")
def projects_create(
    name: str,
    namespace: str = typer.Option(..., "-n", "--namespace"),
    description: str = typer.Option("", "--description"),
) -> None:
    """Create a multi-tenant project, K8s Namespace, and ingress NetworkPolicy."""
    data = _api(
        "post",
        "/v1/projects",
        json={"name": name, "namespace": namespace, "description": description},
    ).json()
    _emit_message(
        f"Created project '{name}' (namespace={namespace})",
        f"[green]Created project '{_safe(name)}' (namespace={_safe(namespace)})[/green]",
        data=data,
    )


@projects_app.command("delete")
def projects_delete(project_id: str) -> None:
    """Delete a project registration."""
    data = _api("delete", f"/v1/projects/{project_id}").json()
    _emit_message(
        f"Deleted project {project_id}",
        f"[yellow]Deleted project {_safe(project_id)}[/yellow]",
        data={"id": project_id, **data},
    )


@projects_app.command("select")
def projects_select(
    namespace: str | None = typer.Argument(None, help="Namespace to set as the active default"),
    clear: bool = typer.Option(False, "--clear", help="Clear the saved default namespace"),
) -> None:
    """Select the active default project namespace in local CLI config."""
    global _cli_config
    if clear:
        cfg = load_cli_config()
        cfg.namespace = None
        cfg_path = save_cli_config(cfg)
        _cli_config = cfg
        _emit_message(
            f"Cleared active namespace in {cfg_path}",
            f"[yellow]Cleared default namespace[/yellow] ({_safe(cfg_path)})",
            data={"namespace": None, "configPath": str(cfg_path)},
        )
        return
    if not namespace or not namespace.strip():
        raise typer.BadParameter("Provide a namespace or pass --clear")
    ns = namespace.strip()
    cfg = load_cli_config()
    cfg.namespace = ns
    cfg_path = save_cli_config(cfg)
    _cli_config = cfg
    _emit_message(
        f"Selected default namespace '{ns}' in {cfg_path}",
        f"[green]Selected default namespace '{_safe(ns)}'[/green] ({_safe(cfg_path)})",
        data={"namespace": ns, "configPath": str(cfg_path)},
    )


# ---------- Signed Webhooks ----------


@webhooks_app.command("list")
def webhooks_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List configured event webhooks."""
    items = _api("get", "/v1/webhooks", params=_ns_params(namespace)).json()
    _print_table(
        "Event Webhooks",
        ("ID", "Name", "Namespace", "URL", "Events"),
        (
            (w["id"][:12], w["name"], w["namespace"], w["url"], ", ".join(w["events"]))
            for w in items
        ),
        raw_data=items,
    )


@webhooks_app.command("create")
def webhooks_create(
    name: str,
    url: str = typer.Option(..., "--url"),
    namespace: str | None = typer.Option(
        None,
        "-n",
        "--namespace",
        help="Defaults to $VOICEPLANE_NAMESPACE, selected project, or voiceplane-agents",
    ),
) -> None:
    """Register a signed event webhook (signing secret printed once)."""
    data = _api(
        "post",
        "/v1/webhooks",
        json={"name": name, "url": url, "namespace": namespace or _default_namespace()},
    ).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
        return
    if _output_format == OutputFormat.PLAIN:
        sys.stdout.write(f"{sanitize_terminal_text(data['secret'])}\n")
        return
    console.print(f"[green]Created webhook '{_safe(data['name'])}'[/green]")
    console.print(
        f"[bold yellow]Signing secret (shown once):[/bold yellow] {_safe(data['secret'])}"
    )


@webhooks_app.command("test")
def webhooks_test(webhook_id: str) -> None:
    """Send a test event delivery to a webhook."""
    data = _api("post", f"/v1/webhooks/{webhook_id}/test", timeout=15.0).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
    elif _output_format == OutputFormat.PLAIN:
        _print_kv("Webhook Test", ((k, v) for k, v in data.items()), raw_data=data)
    else:
        console.print_json(data=data)


# ---------- Audit Logs & Analytics ----------


@audit_app.command("list")
def audit_list(
    action: str | None = typer.Option(None, "--action"),
    actor: str | None = typer.Option(None, "--actor"),
    limit: int = typer.Option(50, "--limit"),
) -> None:
    """List immutable control-plane audit log entries."""
    params: dict[str, object] = {"limit": limit}
    if action:
        params["action"] = action
    if actor:
        params["actor"] = actor
    rows = _api("get", "/v1/audit-logs", params=params).json()
    _print_table(
        "Audit Logs",
        ("Timestamp", "Actor", "Action", "Resource", "Outcome"),
        (
            (
                row["timestamp"],
                row["actorEmail"],
                row["action"],
                f"{row['resourceType']}:{row.get('resourceId') or ''}",
                row["outcome"],
            )
            for row in rows
        ),
        raw_data=rows,
    )


@app.command("analytics")
def session_analytics(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """Print session latency (TTFB/TTFA) and token usage rollups."""
    data = _api("get", "/v1/sessions/analytics", params=_ns_params(namespace)).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
    elif _output_format == OutputFormat.PLAIN:
        _print_kv("Session Analytics", ((k, v) for k, v in data.items()), raw_data=data)
    else:
        console.print_json(data=data)
