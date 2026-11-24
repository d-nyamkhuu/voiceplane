"""Typer CLI for managing Pipecat agents, secrets, and sessions on Kubernetes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import typer
import yaml
from pipecat_k8s_common.constants import TransportType
from pipecat_k8s_common.crd import PipecatAgentSpec, ScalingSpec
from rich.console import Console
from rich.table import Table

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

app.add_typer(agent_app, name="agent")
app.add_typer(secrets_app, name="secrets")
app.add_typer(sessions_app, name="sessions")
app.add_typer(keys_app, name="keys")

console = Console()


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

    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/agents",
        headers=_private_headers(),
        json={"name": name, "spec": spec.model_dump(mode="json")},
        timeout=15.0,
    )
    resp.raise_for_status()
    data = resp.json()
    console.print(
        f"[green]Deployed agent '{data['name']}'[/green] "
        f"(revision={data['revision']}, min={data['spec']['scaling']['minAgents']}, "
        f"max={data['spec']['scaling']['maxAgents']})"
    )


@agent_app.command("list")
def agent_list(gateway_url: str | None = typer.Option(None, "--gateway-url")) -> None:
    """List deployed PipecatAgent resources and warm/active pool counts."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/agents",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Pipecat Agents")
    for col in ("Name", "Phase", "Revision", "Warm", "Active", "Draining", "Min/Max", "Image"):
        table.add_column(col)
    for item in resp.json():
        c = item["counts"]
        s = item["spec"]["scaling"]
        table.add_row(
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
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Update minAgents (warm buffer) and maxAgents ceiling live."""
    resp = httpx.patch(
        f"{_gateway_url(gateway_url)}/v1/agents/{name}/scale",
        headers=_private_headers(),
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
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Stream logs from a specific agent pod."""
    url = f"{_gateway_url(gateway_url)}/v1/pods/{pod_name}/logs"
    with httpx.stream(
        "GET",
        url,
        headers=_private_headers(),
        params={"tail": tail, "follow": str(follow).lower()},
        timeout=None,
    ) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            console.print(line)


@agent_app.command("delete")
def agent_delete(
    name: str,
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Delete a PipecatAgent deployment."""
    resp = httpx.delete(
        f"{_gateway_url(gateway_url)}/v1/agents/{name}",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[yellow]Deleted agent '{name}'[/yellow]")


# ---------- Secrets ----------


@secrets_app.command("list")
def secrets_list(gateway_url: str | None = typer.Option(None, "--gateway-url")) -> None:
    """List cluster-local Secret sets and image pull secrets."""
    resp = httpx.get(
        f"{_gateway_url(gateway_url)}/v1/secrets",
        headers=_private_headers(),
        timeout=10.0,
    )
    resp.raise_for_status()
    table = Table(title="Cluster-Local Secrets")
    for col in ("Name", "Type", "Keys"):
        table.add_column(col)
    for s in resp.json():
        table.add_row(s["name"], s["type"], ", ".join(s["keys"]))
    console.print(table)


@secrets_app.command("set")
def secrets_set(
    name: str,
    pairs: list[str] = typer.Argument(None, help="KEY=VALUE pairs"),
    env_file: Path | None = typer.Option(None, "--file", help="Load KEY=VALUE from .env file"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create or update a cluster-local Kubernetes Secret set."""
    data: dict[str, str] = {}
    if env_file and env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, v = stripped.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
    for pair in pairs or []:
        if "=" not in pair:
            raise typer.BadParameter(f"Expected KEY=VALUE, got: {pair}")
        k, v = pair.split("=", 1)
        data[k] = v

    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/secrets",
        headers=_private_headers(),
        json={"name": name, "data": data},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Updated secret set '{name}' ({len(data)} keys)[/green]")


@secrets_app.command("image-pull-secret")
def secrets_image_pull(
    name: str,
    server: str = typer.Option(..., "--server"),
    username: str = typer.Option(..., "--username"),
    password: str = typer.Option(..., "--password", prompt=True, hide_input=True),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create or update a Kubernetes dockerconfigjson image pull secret."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/secrets/image-pull",
        headers=_private_headers(),
        json={"name": name, "server": server, "username": username, "password": password},
        timeout=10.0,
    )
    resp.raise_for_status()
    console.print(f"[green]Updated image pull secret '{name}' for {server}[/green]")


# ---------- Sessions ----------


@sessions_app.command("list")
def sessions_list(
    agent: str | None = typer.Option(None, "--agent"),
    status: str | None = typer.Option(None, "--status"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """List active and historical agent sessions."""
    params = {k: v for k, v in {"agent": agent, "status": status}.items() if v}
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
        table.add_row(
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
        table.add_row(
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
    expires_in_days: int | None = typer.Option(None, "--expires-days"),
    gateway_url: str | None = typer.Option(None, "--gateway-url"),
) -> None:
    """Create a new API key (printed once)."""
    resp = httpx.post(
        f"{_gateway_url(gateway_url)}/v1/api-keys",
        headers=_private_headers(),
        json={
            "name": name,
            "keyType": key_type,
            "role": role,
            "expiresInDays": expires_in_days,
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    data = resp.json()
    console.print(f"[green]Created {data['keyType']} API key '{data['name']}'[/green]")
    console.print(f"[bold yellow]Key (shown once):[/bold yellow] {data['key']}")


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
