"""Typer CLI for managing Pipecat agents, secrets, and sessions on Kubernetes."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import httpx
import typer
import yaml
from pipecat_k8s_common.constants import TransportType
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
app.add_typer(projects_app, name="orgs")
app.add_typer(projects_app, name="projects")
app.add_typer(webhooks_app, name="webhooks")
app.add_typer(audit_app, name="audit")

console = Console()
err_console = Console(stderr=True)

DEFAULT_NAMESPACE = "pipecat-agents"

# CSI/OSC/other ESC sequences, then any remaining C0/C1 control characters except tab.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL / ST
    r"|\x1b[PX^_][^\x1b]*\x1b\\"  # DCS/SOS/PM/APC ... ST
    r"|\x1b[@-Z\\-_]"  # 2-byte ESC sequences
    r"|\x9b[0-?]*[ -/]*[@-~]"  # 8-bit CSI
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]")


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


def _add_row(table: Table, *values: object) -> None:
    table.add_row(*(_cell(v) for v in values))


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


def _gateway_url(override: str | None = None) -> str:
    return (override or os.getenv("PIPECAT_K8S_URL", "http://localhost:8000")).rstrip("/")


def _private_headers(api_key: str | None = None) -> dict[str, str]:
    key = api_key or os.getenv("PIPECAT_PRIVATE_API_KEY", "")
    return {"Authorization": f"Bearer {key}"} if key else {}


def _public_headers(api_key: str | None = None) -> dict[str, str]:
    key = api_key or os.getenv("PIPECAT_PUBLIC_API_KEY", "")
    return {"Authorization": f"Bearer {key}"} if key else {}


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
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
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
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/agents",
        headers=_private_headers(),
        json=body,
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    console.print(
        f"[green]Deployed agent '{_safe(data['name'])}'[/green] "
        f"(ns={_safe(data['namespace'])}, revision={_safe(data['revision'])}, "
        f"min={data['spec']['scaling']['minAgents']}, "
        f"max={data['spec']['scaling']['maxAgents']})"
    )


@agent_app.command("list")
def agent_list(
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List deployed PipecatAgent resources and warm/active pool counts."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/agents",
        headers=_private_headers(),
        params=_ns_params(namespace),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Pipecat Agents")
    for col in ("Name", "Phase", "Revision", "Warm", "Active", "Draining", "Min/Max", "Image"):
        table.add_column(col)
    for item in resp.json():
        c = item["counts"]
        s = item["spec"]["scaling"]
        _add_row(
            table,
            item["name"],
            item["phase"],
            item["revision"],
            str(c["warm"]),
            str(c["active"]),
            str(c["draining"]),
            f"{s['minAgents']}/{s['maxAgents']}",
            item["spec"]["image"],
        )
    console.print(table)


@agent_app.command("scale")
def agent_scale(
    name: str,
    min_agents: int = typer.Option(..., "--min-agents"),
    max_agents: int = typer.Option(..., "--max-agents"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Update minAgents (warm buffer) and maxAgents ceiling live."""
    resp = httpx.patch(
        f"{_gateway_url(gateway_url)}/v1/agents/{name}/scale",
        headers=_private_headers(),
        params=_ns_params(namespace),
        json={"minAgents": min_agents, "maxAgents": max_agents},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(
        f"[green]Scaled '{name}' -> minAgents={min_agents}, maxAgents={max_agents}[/green]"
    )


@agent_app.command("start")
def agent_start(
    name: str,
    transport: TransportType = typer.Option(TransportType.LIVEKIT, "--transport"),
    body_json: str = typer.Option("{}", "--body"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Start an on-demand session via POST /v1/public/{agent}/start."""
    payload: dict[str, object] = {
        "transport": transport.value,
        "createLiveKitRoom": transport == TransportType.LIVEKIT,
        "createDailyRoom": transport == TransportType.DAILY,
        "body": json.loads(body_json),
    }
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/public/{name}/start",
        headers=_public_headers(),
        params=_ns_params(namespace),
        json=payload,
        timeout=65.0,
    )
    resp.raise_for_status()
    console.print_json(data=resp.json())


@agent_app.command("logs")
def agent_logs(
    pod_name: str,
    tail: int = typer.Option(200, "--tail"),
    follow: bool = typer.Option(False, "-f", "--follow"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Stream logs from a specific agent pod."""
    url = f"{_gateway_url(gateway_url)}/v1/pods/{pod_name}/logs"
    params = {"tail": tail, "follow": str(follow).lower(), **_ns_params(namespace)}
    with httpx.stream(
        "GET",
        url,
        headers=_private_headers(),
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
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Delete a PipecatAgent deployment."""
    resp = httpx.delete(
        f"{_gateway_url(gateway_url)}/v1/agents/{name}",
        headers=_private_headers(),
        params=_ns_params(namespace),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[yellow]Deleted agent '{_safe(name)}'[/yellow]")


# ---------- Secrets ----------


@secrets_app.command("list")
def secrets_list(
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List cluster-local Secret sets and image pull secrets."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/secrets",
        headers=_private_headers(),
        params=_ns_params(namespace),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Cluster-Local Secrets")
    for col in ("Name", "Namespace", "Type", "Keys"):
        table.add_column(col)
    for s in resp.json():
        _add_row(table, s["name"], s.get("namespace", "-"), s["type"], ", ".join(s["keys"]))
    console.print(table)


@secrets_app.command("set")
def secrets_set(
    name: str,
    keys: list[str] = typer.Argument(
        None,
        help=(
            "Secret KEY names. Values are read from stdin (single key, piped) or a hidden prompt. "
            "Legacy KEY=VALUE is still accepted but exposes the value in the process list."
        ),
    ),
    env_file: Path | None = typer.Option(
        None, "--file", "--env-file", help="Load KEY=VALUE from .env file"
    ),
    from_file: list[str] = typer.Option(
        None, "--from-file", help="KEY=PATH: read the value of KEY from a file (repeatable)"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create or update a cluster-local Kubernetes Secret set."""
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
    bare_keys = [k for k in (keys or []) if "=" not in k]
    for item in keys or []:
        if "=" in item:
            err_console.print(
                "[yellow]Warning:[/yellow] passing KEY=VALUE on the command line exposes the "
                "value in shell history and the process list; pass only the KEY and enter the "
                "value at the prompt, pipe it on stdin, or use --from-file.",
                highlight=False,
            )
            k, v = item.split("=", 1)
            data[k] = v
    for k in bare_keys:
        data[k] = _read_secret_value(k, allow_stdin=len(bare_keys) == 1)
    if not data:
        raise typer.BadParameter("No secret values given (KEY, --from-file or --file)")

    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/secrets",
        headers=_private_headers(),
        params=_ns_params(namespace),
        json={"name": name, "data": data},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Updated secret set '{escape(name)}' ({len(data)} keys)[/green]")


@secrets_app.command("image-pull-secret")
def secrets_image_pull(
    name: str,
    server: str = typer.Option(..., "--server"),
    username: str = typer.Option(..., "--username"),
    password: str | None = typer.Option(
        None,
        "--password",
        help=(
            "DEPRECATED: visible in the process list. Omit to be prompted, or use --password-stdin."
        ),
    ),
    password_stdin: bool = typer.Option(
        False, "--password-stdin", help="Read the password from stdin"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create or update a Kubernetes dockerconfigjson image pull secret."""
    if password is not None:
        err_console.print(
            "[yellow]Warning:[/yellow] --password exposes the value in shell history and the "
            "process list; prefer the prompt or --password-stdin.",
            highlight=False,
        )
    elif password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    else:
        password = typer.prompt("Registry password", hide_input=True)
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/secrets/image-pull",
        headers=_private_headers(),
        params=_ns_params(namespace),
        json={"name": name, "server": server, "username": username, "password": password},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Updated image pull secret '{escape(name)}' for {escape(server)}[/green]")


# ---------- Sessions ----------


@sessions_app.command("list")
def sessions_list(
    agent: str | None = typer.Option(None, "--agent"),
    status: str | None = typer.Option(None, "--status"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List active and historical agent sessions."""
    params = {
        **{k: v for k, v in {"agent": agent, "status": status}.items() if v},
        **_ns_params(namespace),
    }
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/sessions",
        headers=_private_headers(),
        params=params,
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Agent Sessions")
    for col in ("Session ID", "Agent", "Transport", "Status", "Pod", "Duration (ms)"):
        table.add_column(col)
    for s in resp.json():
        _add_row(
            table,
            s["sessionId"][:12],
            s["agentName"],
            s["transport"],
            s["status"],
            s["podName"],
            str(s["durationMs"] or "-"),
        )
    console.print(table)


@sessions_app.command("stop")
def sessions_stop(
    session_id: str,
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Gracefully terminate an active session."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/sessions/{session_id}/stop",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[yellow]Stopped session {session_id}[/yellow]")


# ---------- API Keys ----------


@keys_app.command("list")
def keys_list(gateway_url: str | None = typer.Option(None, "--gateway-url")) -> None:
    """List created API keys."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/api-keys",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="API Keys")
    for col in ("ID", "Name", "Type", "Prefix", "Role", "Status"):
        table.add_column(col)
    for k in resp.json():
        _add_row(
            table,
            k["id"][:12],
            k["name"],
            k["keyType"],
            f"{k['keyPrefix']}...",
            k["role"],
            "revoked" if k["isRevoked"] else "active",
        )
    console.print(table)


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
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create a new API key (printed once)."""
    raw = namespaces if namespaces is not None else _default_namespace()
    allowed = [ns.strip() for ns in raw.split(",") if ns.strip()] or [_default_namespace()]
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/api-keys",
        headers=_private_headers(),
        json={
            "name": name,
            "keyType": key_type,
            "role": role,
            "allowedNamespaces": allowed,
            "expiresInDays": expires_in_days,
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    console.print(
        f"[green]Created {_safe(data['keyType'])} API key '{_safe(data['name'])}'[/green]"
    )
    console.print(f"[bold yellow]Key (shown once):[/bold yellow] {_safe(data['key'])}")


@keys_app.command("revoke")
def keys_revoke(
    key_id: str,
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Revoke an API key by ID."""
    resp = httpx.delete(
        f"{_gateway_url(gateway_url)}/v1/api-keys/{key_id}",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[yellow]Revoked API key {key_id}[/yellow]")


# ---------- Multi-Tenant Projects ----------


@projects_app.command("list")
def projects_list(gateway_url: str | None = typer.Option(None, "--gateway-url")) -> None:
    """List multi-tenant projects and Kubernetes namespaces."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/projects", headers=_private_headers(), timeout=10.0
    )
    resp.raise_for_status()
    table = Table(title="Multi-Tenant Projects")
    for col in ("ID", "Name", "Namespace", "Description"):
        table.add_column(col)
    for p in resp.json():
        _add_row(table, p["id"][:12], p["name"], p["namespace"], p.get("description", ""))
    console.print(table)


@projects_app.command("create")
def projects_create(
    name: str,
    namespace: str = typer.Option(..., "-n", "--namespace"),
    description: str = typer.Option("", "--description"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create a multi-tenant project, K8s Namespace, and ingress NetworkPolicy."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/projects",
        headers=_private_headers(),
        json={"name": name, "namespace": namespace, "description": description},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Created project '{_safe(name)}' (namespace={_safe(namespace)})[/green]")


@projects_app.command("delete")
def projects_delete(
    project_id: str, gateway_url: str | None = typer.Option(None, "--gateway-url")
) -> None:
    """Delete a project registration."""
    resp = httpx.delete(
        f"{_gateway_url(gateway_url)}/v1/projects/{project_id}",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[yellow]Deleted project {project_id}[/yellow]")


# ---------- Signed Webhooks ----------


@webhooks_app.command("list")
def webhooks_list(
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List configured event webhooks."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/webhooks",
        headers=_private_headers(),
        params=_ns_params(namespace),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Event Webhooks")
    for col in ("ID", "Name", "Namespace", "URL", "Events"):
        table.add_column(col)
    for w in resp.json():
        _add_row(table, w["id"][:12], w["name"], w["namespace"], w["url"], ", ".join(w["events"]))
    console.print(table)


@webhooks_app.command("create")
def webhooks_create(
    name: str,
    url: str = typer.Option(..., "--url"),
    namespace: str | None = typer.Option(
        None, "-n", "--namespace", help="Defaults to $PIPECAT_NAMESPACE or pipecat-agents"
    ),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Register a signed event webhook (signing secret printed once)."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/webhooks",
        headers=_private_headers(),
        json={"name": name, "url": url, "namespace": namespace or _default_namespace()},
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    console.print(f"[green]Created webhook '{_safe(data['name'])}'[/green]")
    console.print(
        f"[bold yellow]Signing secret (shown once):[/bold yellow] {_safe(data['secret'])}"
    )


@webhooks_app.command("test")
def webhooks_test(
    webhook_id: str, gateway_url: str | None = typer.Option(None, "--gateway-url")
) -> None:
    """Send a test event delivery to a webhook."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/webhooks/{webhook_id}/test",
        headers=_private_headers(),
        timeout=15.0,
    )
    resp.raise_for_status()
    console.print_json(data=resp.json())


# ---------- Audit Logs & Analytics ----------


@audit_app.command("list")
def audit_list(
    action: str | None = typer.Option(None, "--action"),
    actor: str | None = typer.Option(None, "--actor"),
    limit: int = typer.Option(50, "--limit"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List immutable control-plane audit log entries."""
    params: dict[str, object] = {"limit": limit}
    if action:
        params["action"] = action
    if actor:
        params["actor"] = actor
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/audit-logs",
        headers=_private_headers(),
        params=params,
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Audit Logs")
    for col in ("Timestamp", "Actor", "Action", "Resource", "Outcome"):
        table.add_column(col)
    for row in resp.json():
        _add_row(
            table,
            row["timestamp"],
            row["actorEmail"],
            row["action"],
            f"{row['resourceType']}:{row.get('resourceId') or ''}",
            row["outcome"],
        )
    console.print(table)


@app.command("analytics")
def session_analytics(
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Print session latency (TTFB/TTFA) and token usage rollups."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/sessions/analytics",
        headers=_private_headers(),
        params=_ns_params(namespace),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print_json(data=resp.json())
