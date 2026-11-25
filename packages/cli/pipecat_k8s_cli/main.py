"""Typer CLI for managing Pipecat agents, secrets, and sessions on Kubernetes."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import httpx
import typer
import yaml
from pipecat_k8s_common.constants import DEFAULT_AGENTS_NAMESPACE, TransportType
from pipecat_k8s_common.crd import PipecatAgentSpec, ScalingSpec
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from pipecat_k8s_cli.config import load_pcc_deploy_toml, to_crd_manifest

app = typer.Typer(
    name="pipecat-k8s",
    help="Deploy, scale, and operate self-hosted Pipecat voice AI agents on Kubernetes.",
    no_args_is_help=True,
)
agent_app = typer.Typer(help="Inspect, scale, start, and view logs for deployed agents.")
secrets_app = typer.Typer(help="Manage cluster-local Kubernetes Secret sets and pull secrets.")
sessions_app = typer.Typer(help="Inspect and control active/historical agent sessions.")
keys_app = typer.Typer(help="Create, list, and revoke public/private API keys.")
projects_app = typer.Typer(help="Manage multi-tenant projects (Kubernetes namespaces).")
webhooks_app = typer.Typer(help="Manage HMAC-signed outbound event webhooks.")
audit_app = typer.Typer(help="Inspect and export immutable SOC 2 / HIPAA audit logs.")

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

# Set by the root callback from --gateway-url / $PIPECAT_K8S_URL.
_gateway_base = DEFAULT_GATEWAY_URL

# CSI/OSC/other ESC sequences, then any remaining C0/C1 control characters except tab.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL / ST
    r"|\x1b[PX^_][^\x1b]*\x1b\\"  # DCS/SOS/PM/APC ... ST
    r"|\x1b[@-Z\\-_]"  # 2-byte ESC sequences
    r"|\x9b[0-?]*[ -/]*[@-~]"  # 8-bit CSI
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")


@app.callback()
def _root(
    gateway_url: str = typer.Option(
        DEFAULT_GATEWAY_URL, "--gateway-url", envvar="PIPECAT_K8S_URL", help="Gateway base URL"
    ),
) -> None:
    global _gateway_base
    _gateway_base = gateway_url.rstrip("/")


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


def _print_table(title: str, columns: Iterable[str], rows: Iterable[Iterable[object]]) -> None:
    """Render untrusted server rows as a table; every cell goes through `_cell`."""
    table = Table(title=title)
    for col in columns:
        table.add_column(col)
    for row in rows:
        table.add_row(*(_cell(v) for v in row))
    console.print(table)


def _print_untrusted(line: object) -> None:
    """Print one line of untrusted text (pod logs) verbatim: no markup, emoji or highlighting."""
    console.print(
        sanitize_terminal_text(line), markup=False, highlight=False, emoji=False, soft_wrap=True
    )


def _default_namespace() -> str:
    return os.getenv("PIPECAT_NAMESPACE") or DEFAULT_NAMESPACE


def _read_secret_value(key: str, *, allow_stdin: bool) -> str:
    """Read a secret value without putting it on argv: stdin when piped, else a hidden prompt."""
    if allow_stdin and not sys.stdin.isatty():
        return sys.stdin.read().rstrip("\r\n")
    return typer.prompt(f"Value for {key}", hide_input=True)


def _ns_params(namespace: str | None) -> dict[str, str]:
    ns = namespace or os.getenv("PIPECAT_NAMESPACE")
    return {"namespace": ns} if ns else {}


def _auth_headers(*, public: bool = False) -> dict[str, str]:
    key = os.getenv("PIPECAT_PUBLIC_API_KEY" if public else "PIPECAT_PRIVATE_API_KEY", "")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _api(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any = None,
    public: bool = False,
    timeout: float = 10.0,
) -> httpx.Response:
    """Call the gateway with the CLI's auth header and raise on HTTP error status."""
    kwargs: dict[str, Any] = {"headers": _auth_headers(public=public), "timeout": timeout}
    if params:
        kwargs["params"] = params
    if json is not None:
        kwargs["json"] = json
    resp = getattr(httpx, method)(f"{_gateway_base}{path}", **kwargs)
    resp.raise_for_status()
    return resp


@app.command()
def init(
    name: str = typer.Option("my-voice-agent", prompt="Agent name"),
    image: str = typer.Option("pipecat-k8s/example-livekit-agent:dev", prompt="Container image"),
    min_agents: int = typer.Option(1, help="Pre-warmed idle pods"),
    max_agents: int = typer.Option(10, help="Max concurrent pods"),
    output: Path = typer.Option(Path("pcc-deploy.toml"), help="Output config path"),
) -> None:
    """Scaffold a Pipecat Cloud-compatible pcc-deploy.toml file."""
    content = f'''agent_name = "{name}"
image = "{image}"
agent_profile = "agent-1x"
# secret_set = "my-agent-secrets"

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
    console.print(f"[green]Created {output}[/green]")


@app.command()
def deploy(
    config_file: Path = typer.Option(Path("pcc-deploy.toml"), "-f", "--file"),
    agent_name: str | None = typer.Option(None, "--name", help="Override agent name"),
    image: str | None = typer.Option(None, "--image", help="Override container image"),
    min_agents: int | None = typer.Option(None, "--min-agents"),
    max_agents: int | None = typer.Option(None, "--max-agents"),
    profile: str | None = typer.Option(None, "--profile"),
    secret_set: str | None = typer.Option(None, "--secrets"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print PipecatAgent CRD YAML only"),
) -> None:
    """Deploy or update a PipecatAgent from pcc-deploy.toml or CLI flags."""
    if config_file.exists():
        name, spec = load_pcc_deploy_toml(config_file)
    else:
        if not agent_name or not image:
            console.print("[red]Provide pcc-deploy.toml or both --name and --image[/red]")
            raise typer.Exit(1)
        name = agent_name
        spec = PipecatAgentSpec(image=image)

    if agent_name:
        name = agent_name
    if image:
        spec.image = image
    if profile:
        spec.agentProfile = profile
    if secret_set and secret_set not in spec.secretRefs:
        spec.secretRefs.append(secret_set)
    if min_agents is not None or max_agents is not None:
        spec.scaling = ScalingSpec(
            minAgents=min_agents if min_agents is not None else spec.scaling.minAgents,
            maxAgents=max_agents if max_agents is not None else spec.scaling.maxAgents,
            cooldownSeconds=spec.scaling.cooldownSeconds,
            reusePolicy=spec.scaling.reusePolicy,
            coldStartTimeoutSeconds=spec.scaling.coldStartTimeoutSeconds,
        )

    if dry_run:
        console.print(yaml.safe_dump(to_crd_manifest(name, spec), sort_keys=False))
        return

    body: dict[str, object] = {"name": name, "spec": spec.model_dump(mode="json")}
    target_ns = namespace or os.getenv("PIPECAT_NAMESPACE")
    if target_ns:
        body["namespace"] = target_ns
    data = _api("post", "/v1/agents", json=body, timeout=15.0).json()
    console.print(
        f"[green]Deployed agent '{_safe(data['name'])}'[/green] "
        f"(ns={_safe(data['namespace'])}, revision={_safe(data['revision'])}, "
        f"min={data['spec']['scaling']['minAgents']}, "
        f"max={data['spec']['scaling']['maxAgents']})"
    )


@agent_app.command("list")
def agent_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List deployed PipecatAgent resources and warm/active pool counts."""
    _print_table(
        "Pipecat Agents",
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
            for item in _api("get", "/v1/agents", params=_ns_params(namespace)).json()
        ),
    )


@agent_app.command("scale")
def agent_scale(
    name: str,
    min_agents: int = typer.Option(..., "--min-agents"),
    max_agents: int = typer.Option(..., "--max-agents"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Update minAgents (warm buffer) and maxAgents ceiling live."""
    _api(
        "patch",
        f"/v1/agents/{name}/scale",
        params=_ns_params(namespace),
        json={"minAgents": min_agents, "maxAgents": max_agents},
    )
    console.print(
        f"[green]Scaled '{name}' -> minAgents={min_agents}, maxAgents={max_agents}[/green]"
    )


@agent_app.command("start")
def agent_start(
    name: str,
    transport: TransportType = typer.Option(TransportType.LIVEKIT, "--transport"),
    body_json: str = typer.Option("{}", "--body"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Start an on-demand session via POST /v1/public/{agent}/start."""
    payload: dict[str, object] = {
        "transport": transport.value,
        "createLiveKitRoom": transport == TransportType.LIVEKIT,
        "createDailyRoom": transport == TransportType.DAILY,
        "body": json.loads(body_json),
    }
    data = _api(
        "post",
        f"/v1/public/{name}/start",
        params=_ns_params(namespace),
        json=payload,
        public=True,
        timeout=65.0,
    ).json()
    console.print_json(data=data)


@agent_app.command("logs")
def agent_logs(
    pod_name: str,
    tail: int = typer.Option(200, "--tail"),
    follow: bool = typer.Option(False, "-f", "--follow"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Stream logs from a specific agent pod."""
    params = {"tail": tail, "follow": str(follow).lower(), **_ns_params(namespace)}
    with httpx.stream(
        "GET",
        f"{_gateway_base}/v1/pods/{pod_name}/logs",
        headers=_auth_headers(),
        params=params,
        timeout=None,
    ) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            _print_untrusted(line)


@agent_app.command("delete")
def agent_delete(
    name: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Delete a PipecatAgent deployment."""
    _api("delete", f"/v1/agents/{name}", params=_ns_params(namespace))
    console.print(f"[yellow]Deleted agent '{_safe(name)}'[/yellow]")


# ---------- Secrets ----------


@secrets_app.command("list")
def secrets_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List cluster-local Secret sets and image pull secrets."""
    _print_table(
        "Cluster-Local Secrets",
        ("Name", "Namespace", "Type", "Keys"),
        (
            (s["name"], s.get("namespace", "-"), s["type"], ", ".join(s["keys"]))
            for s in _api("get", "/v1/secrets", params=_ns_params(namespace)).json()
        ),
    )


@secrets_app.command("set")
def secrets_set(
    name: str,
    keys: list[str] = typer.Argument(
        None,
        help="Secret KEY names. Values are read from stdin (single key, piped) or a hidden prompt.",
    ),
    env_file: Path | None = typer.Option(
        None, "--file", "--env-file", help="Load KEY=VALUE from .env file"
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
            "process list. Enter the value at the prompt, pipe it on stdin, or use --from-file.",
            param_hint="KEYS",
        )
    data: dict[str, str] = {}
    if env_file:
        if not env_file.exists():
            raise typer.BadParameter(f"File not found: {env_file}")
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, v = stripped.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
    for spec in from_file or []:
        if "=" not in spec:
            raise typer.BadParameter(f"Expected KEY=PATH for --from-file, got: {spec}")
        k, path = spec.split("=", 1)
        data[k.strip()] = Path(path).expanduser().read_text(encoding="utf-8").rstrip("\r\n")
    for k in keys:
        data[k] = _read_secret_value(k, allow_stdin=len(keys) == 1)
    if not data:
        raise typer.BadParameter("No secret values given (KEY, --from-file or --file)")

    _api("post", "/v1/secrets", params=_ns_params(namespace), json={"name": name, "data": data})
    console.print(f"[green]Updated secret set '{escape(name)}' ({len(data)} keys)[/green]")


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
    _api(
        "post",
        "/v1/secrets/image-pull",
        params=_ns_params(namespace),
        json={"name": name, "server": server, "username": username, "password": password},
    )
    console.print(f"[green]Updated image pull secret '{escape(name)}' for {escape(server)}[/green]")


# ---------- Sessions ----------


@sessions_app.command("list")
def sessions_list(
    agent: str | None = typer.Option(None, "--agent"),
    status: str | None = typer.Option(None, "--status"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """List active and historical agent sessions."""
    params = {
        **{k: v for k, v in {"agent": agent, "status": status}.items() if v},
        **_ns_params(namespace),
    }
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
            for s in _api("get", "/v1/sessions", params=params).json()
        ),
    )


@sessions_app.command("stop")
def sessions_stop(session_id: str) -> None:
    """Gracefully terminate an active session."""
    _api("post", f"/v1/sessions/{session_id}/stop")
    console.print(f"[yellow]Stopped session {session_id}[/yellow]")


# ---------- API Keys ----------


@keys_app.command("list")
def keys_list() -> None:
    """List created API keys."""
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
            for k in _api("get", "/v1/api-keys").json()
        ),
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
            "($PIPECAT_NAMESPACE or pipecat-agents). Pass '*' explicitly for all namespaces."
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
    console.print(
        f"[green]Created {_safe(data['keyType'])} API key '{_safe(data['name'])}'[/green]"
    )
    console.print(f"[bold yellow]Key (shown once):[/bold yellow] {_safe(data['key'])}")


@keys_app.command("revoke")
def keys_revoke(key_id: str) -> None:
    """Revoke an API key by ID."""
    _api("delete", f"/v1/api-keys/{key_id}")
    console.print(f"[yellow]Revoked API key {key_id}[/yellow]")


# ---------- Multi-Tenant Projects ----------


@projects_app.command("list")
def projects_list() -> None:
    """List multi-tenant projects and Kubernetes namespaces."""
    _print_table(
        "Multi-Tenant Projects",
        ("ID", "Name", "Namespace", "Description"),
        (
            (p["id"][:12], p["name"], p["namespace"], p.get("description", ""))
            for p in _api("get", "/v1/projects").json()
        ),
    )


@projects_app.command("create")
def projects_create(
    name: str,
    namespace: str = typer.Option(..., "-n", "--namespace"),
    description: str = typer.Option("", "--description"),
) -> None:
    """Create a multi-tenant project, K8s Namespace, and ingress NetworkPolicy."""
    _api(
        "post",
        "/v1/projects",
        json={"name": name, "namespace": namespace, "description": description},
    )
    console.print(f"[green]Created project '{_safe(name)}' (namespace={_safe(namespace)})[/green]")


@projects_app.command("delete")
def projects_delete(project_id: str) -> None:
    """Delete a project registration."""
    _api("delete", f"/v1/projects/{project_id}")
    console.print(f"[yellow]Deleted project {project_id}[/yellow]")


# ---------- Signed Webhooks ----------


@webhooks_app.command("list")
def webhooks_list(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """List configured event webhooks."""
    _print_table(
        "Event Webhooks",
        ("ID", "Name", "Namespace", "URL", "Events"),
        (
            (w["id"][:12], w["name"], w["namespace"], w["url"], ", ".join(w["events"]))
            for w in _api("get", "/v1/webhooks", params=_ns_params(namespace)).json()
        ),
    )


@webhooks_app.command("create")
def webhooks_create(
    name: str,
    url: str = typer.Option(..., "--url"),
    namespace: str | None = typer.Option(
        None, "-n", "--namespace", help="Defaults to $PIPECAT_NAMESPACE or pipecat-agents"
    ),
) -> None:
    """Register a signed event webhook (signing secret printed once)."""
    data = _api(
        "post",
        "/v1/webhooks",
        json={"name": name, "url": url, "namespace": namespace or _default_namespace()},
    ).json()
    console.print(f"[green]Created webhook '{_safe(data['name'])}'[/green]")
    console.print(
        f"[bold yellow]Signing secret (shown once):[/bold yellow] {_safe(data['secret'])}"
    )


@webhooks_app.command("test")
def webhooks_test(webhook_id: str) -> None:
    """Send a test event delivery to a webhook."""
    console.print_json(data=_api("post", f"/v1/webhooks/{webhook_id}/test", timeout=15.0).json())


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
            for row in _api("get", "/v1/audit-logs", params=params).json()
        ),
    )


@app.command("analytics")
def session_analytics(namespace: str | None = typer.Option(None, "-n", "--namespace")) -> None:
    """Print session latency (TTFB/TTFA) and token usage rollups."""
    data = _api("get", "/v1/sessions/analytics", params=_ns_params(namespace)).json()
    console.print_json(data=data)
