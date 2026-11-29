"""Typer CLI for managing Voiceplane agents, secrets, and sessions on Kubernetes."""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import tomllib
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
import typer
import yaml
from click.core import ParameterSource
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from voiceplane_common.constants import DEFAULT_AGENTS_NAMESPACE, ReusePolicy, TransportType
from voiceplane_common.crd import ScalingSpec, VoiceAgentSpec
from voiceplane_common.models import VoiceAgentSpecInput

from voiceplane_cli.config import (
    DEFAULT_DEPLOY_CONFIG,
    DEFAULT_RUNNER_IMAGE,
    CLIConfig,
    _toml_quote,
    cli_config_path,
    load_cli_config,
    load_deploy_toml,
    peek_deploy_agent_name,
    save_cli_config,
    to_crd_manifest,
)


class OutputFormat(StrEnum):
    RICH = "rich"
    PLAIN = "plain"
    JSON = "json"


class DialoutProvider(StrEnum):
    LIVEKIT_SIP = "livekit_sip"
    TWILIO = "twilio"
    TELNYX = "telnyx"
    SIP = "sip"


class TransferMode(StrEnum):
    COLD = "cold"
    WARM = "warm"


app = typer.Typer(
    name="voiceplane",
    help="Deploy, scale, and operate self-hosted Voiceplane voice AI agents on Kubernetes.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
auth_app = typer.Typer(
    help="Authenticate with a Voiceplane gateway and manage local credentials.",
    pretty_exceptions_show_locals=False,
)
agent_app = typer.Typer(
    help="Inspect, scale, roll back, start, and view logs for deployed agents.",
    pretty_exceptions_show_locals=False,
)
secrets_app = typer.Typer(
    help="Manage cluster-local Kubernetes Secret sets and pull secrets.",
    pretty_exceptions_show_locals=False,
)
sessions_app = typer.Typer(
    help="Inspect and control active/historical agent sessions.",
    pretty_exceptions_show_locals=False,
)
keys_app = typer.Typer(
    help="Create, list, and revoke public/private API keys.",
    pretty_exceptions_show_locals=False,
)
projects_app = typer.Typer(
    help="Manage multi-tenant projects (Kubernetes namespaces) and context.",
    pretty_exceptions_show_locals=False,
)
webhooks_app = typer.Typer(
    help="Manage HMAC-signed outbound event webhooks.",
    pretty_exceptions_show_locals=False,
)
audit_app = typer.Typer(
    help="Inspect and export immutable SOC 2 / HIPAA audit logs.",
    pretty_exceptions_show_locals=False,
)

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


_STARTER_BOT_PY = '''"""Starter Voiceplane Pipecat voice agent.

Run locally:
    voiceplane dev

Deploy directly to Kubernetes (no Docker build required):
    voiceplane deploy
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from voiceplane_runner.types import (
    LiveKitRunnerArguments,
    RunnerArguments,
    WebSocketRunnerArguments,
)

logger = logging.getLogger("voiceplane.agent")
_PREWARMED: dict[str, Any] = {}


async def prewarm() -> None:
    """Runs once during Pending -> Warm before this pod accepts live calls."""
    try:
        from pipecat.audio.vad.silero import SileroVADAnalyzer  # type: ignore[import-not-found]

        _PREWARMED["vad"] = SileroVADAnalyzer()
        logger.info("Prewarmed SileroVADAnalyzer")
    except Exception:
        _PREWARMED["vad"] = None


async def bot(runner_args: RunnerArguments) -> None:
    """Entrypoint invoked when a warm pod is claimed for a voice session."""
    observer = runner_args.create_timeline_observer()

    if isinstance(runner_args, LiveKitRunnerArguments) and (
        os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")
    ):
        from pipecat.pipeline.pipeline import Pipeline
        from pipecat.pipeline.worker import PipelineParams, PipelineWorker
        from pipecat.processors.aggregators.llm_context import LLMContext
        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair,
            LLMUserAggregatorParams,
        )
        from pipecat.services.deepgram.stt import DeepgramSTTService
        from pipecat.services.deepgram.tts import DeepgramTTSService
        from pipecat.services.openai.llm import OpenAILLMService
        from pipecat.transports.livekit.transport import LiveKitParams, LiveKitTransport
        from pipecat.workers.runner import WorkerRunner

        transport = LiveKitTransport(
            url=runner_args.url,
            token=runner_args.token,
            room_name=runner_args.room_name,
            params=LiveKitParams(audio_in_enabled=True, audio_out_enabled=True),
        )
        stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])
        llm = OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"])
        tts = DeepgramTTSService(api_key=os.environ["DEEPGRAM_API_KEY"])
        # The LLM only replies to an LLMContextFrame, which the user aggregator emits at the
        # end of each user turn; VAD belongs to the user aggregator in pipecat 1.x.
        context = LLMContext(
            messages=[{"role": "system", "content": "You are a concise, friendly voice agent."}]
        )
        aggregators = LLMContextAggregatorPair(
            context, user_params=LLMUserAggregatorParams(vad_analyzer=_PREWARMED.get("vad"))
        )
        pipeline = Pipeline(
            [
                transport.input(),
                stt,
                aggregators.user(),
                llm,
                tts,
                transport.output(),
                aggregators.assistant(),
            ]
        )
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
            observers=[observer],
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        await runner.run()
        return

    if isinstance(runner_args, WebSocketRunnerArguments):
        ws = runner_args.websocket
        await ws.send_text(json.dumps({"event": "ready", "sessionId": runner_args.session_id}))
        while not runner_args.cancel_event.is_set():
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if text := msg.get("text"):
                await ws.send_text(json.dumps({"echo": text, "sessionId": runner_args.session_id}))
            elif raw := msg.get("bytes"):
                await ws.send_bytes(raw)
        return

    logger.info("Session %s active; waiting for cancel signal...", runner_args.session_id)
    await runner_args.cancel_event.wait()
'''

_STARTER_DOCKERFILE = f"""# syntax=docker/dockerfile:1
ARG RUNNER_BASE={DEFAULT_RUNNER_IMAGE}
FROM ${{RUNNER_BASE}}

# Root-owned and read-only for the non-root runtime user (UID 10001).
COPY --chmod=0644 bot.py /app/bot.py
USER 10001:10001
"""

_STARTER_ENV_EXAMPLE = """# AI provider keys (upload: voiceplane secrets set ai-keys --file .env)
OPENAI_API_KEY=
DEEPGRAM_API_KEY=
ELEVENLABS_API_KEY=

# Optional local LiveKit settings for `voiceplane dev`
LIVEKIT_URL=ws://localhost:7880
LIVEKIT_API_KEY=
LIVEKIT_API_SECRET=
"""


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


_INSECURE_HTTP_WARNED: set[str] = set()


def _warn_if_insecure_remote_http(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "http":
        return
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1", "test"):
        return
    if url not in _INSECURE_HTTP_WARNED:
        _INSECURE_HTTP_WARNED.add(url)
        err_console.print(
            "[yellow]Warning:[/yellow] Sending credentials over unencrypted HTTP to "
            f"{_safe(url)}. Use https:// in production."
        )


def _api(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json: Any = None,
    public: bool = False,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    contains_credentials: bool = False,
) -> httpx.Response:
    """Call the gateway with the CLI's auth header and exit cleanly (code 1) on API errors."""
    req_headers = dict(headers) if headers is not None else _auth_headers(public=public)
    if contains_credentials or req_headers.get("Authorization"):
        _warn_if_insecure_remote_http(_gateway_base)
    kwargs: dict[str, Any] = {"headers": req_headers, "timeout": timeout}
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


def _seg(value: str) -> str:
    """URL-encode a single path segment so identifiers containing /, .., ?, or # cannot traverse."""
    return quote(str(value), safe="")


def _try_fetch_existing_agent_spec(name: str, namespace: str | None) -> dict[str, Any] | None:
    """GET /v1/agents/{name} so updates preserve omitted spec fields and canaries.

    Returns ``None`` only on HTTP 404; fails loudly on auth/5xx/network errors so transient
    failures never silently overwrite an existing agent's canary or configuration.
    """
    headers = _auth_headers()
    if headers.get("Authorization"):
        _warn_if_insecure_remote_http(_gateway_base)
    kwargs: dict[str, Any] = {"headers": headers, "timeout": 5.0}
    ns_p = _ns_params(namespace)
    if ns_p:
        kwargs["params"] = ns_p
    try:
        resp = httpx.get(f"{_gateway_base}/v1/agents/{_seg(name)}", **kwargs)
    except httpx.HTTPError as exc:
        err_console.print(
            f"[red]Failed to check existing agent '{_safe(name)}':[/red] "
            f"{escape(sanitize_terminal_text(exc))}"
        )
        raise typer.Exit(1) from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        detail = sanitize_terminal_text(_extract_error_detail(resp))
        err_console.print(
            f"[red]API error ({resp.status_code}) checking existing agent:[/red] {escape(detail)}"
        )
        raise typer.Exit(1)
    try:
        payload = resp.json()
    except ValueError as exc:
        # A 200 that isn't JSON (a proxy page, a truncated body) is not "no agent": deploying
        # a spec built from the TOML alone would silently drop the agent's other settings.
        err_console.print(
            f"[red]Unexpected non-JSON response checking existing agent '{_safe(name)}'[/red]"
        )
        raise typer.Exit(1) from exc
    if isinstance(payload, dict):
        generation = payload.get("generation")
        if isinstance(generation, int):
            _FETCHED_GENERATIONS[name] = generation
        spec = payload.get("spec")
        if isinstance(spec, dict) and spec:
            return spec
    return None


# metadata.generation of agents read by _try_fetch_existing_agent_spec, sent back on deploy so
# the gateway returns 409 instead of overwriting a spec someone changed in the meantime.
_FETCHED_GENERATIONS: dict[str, int] = {}


def _build_spec_allowing_empty_image(
    raw_spec: dict[str, Any], *, has_bot_code: bool
) -> VoiceAgentSpec:
    if has_bot_code and not raw_spec.get("image"):
        return VoiceAgentSpecInput.model_validate(raw_spec)
    return VoiceAgentSpec.model_validate(raw_spec)


def _read_bot_file_arg(bot_file: Path) -> str:
    if not bot_file.is_file():
        raise typer.BadParameter(f"Bot file not found: {bot_file}", param_hint="--bot-file")
    code = bot_file.read_text(encoding="utf-8")
    if not code.strip():
        raise typer.BadParameter(f"Bot file must not be empty: {bot_file}", param_hint="--bot-file")
    return code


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
            val = v.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            parsed[k.strip()] = val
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

    resp = _api(
        "post",
        "/auth/login",
        json={"email": acct_email, "password": password},
        contains_credentials=True,
    )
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

    me_data: dict[str, Any] | None = None
    if verify and not public:
        # M-20: verify the candidate token directly (bypassing VOICEPLANE_PRIVATE_API_KEY)
        # BEFORE overwriting the persisted CLI config.
        me_data = _api(
            "get",
            "/auth/me",
            headers={"Authorization": f"Bearer {secret}"},
            contains_credentials=True,
        ).json()
        if isinstance(me_data, dict) and me_data.get("authenticated") is False:
            err_console.print(
                "[red]Credential verification failed: token is not authenticated.[/red]"
            )
            raise typer.Exit(1)

    cfg = load_cli_config()
    cfg.gateway_url = _gateway_base
    if public:
        cfg.public_api_key = secret
    else:
        cfg.token = secret
    cfg_path = save_cli_config(cfg)
    _cli_config = cfg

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
    headers = _auth_headers()
    if headers:
        if headers.get("Authorization"):
            _warn_if_insecure_remote_http(_gateway_base)
        try:
            httpx.post(f"{_gateway_base}/auth/logout", headers=headers, timeout=10.0)
        except httpx.HTTPError as exc:
            err_console.print(
                f"[yellow]Warning:[/yellow] remote logout failed "
                f"({escape(sanitize_terminal_text(exc))}); clearing local credentials anyway."
            )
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


# ---------- Init, Local Dev & Deploy ----------


@app.command()
def init(
    ctx: typer.Context,
    name: str = typer.Option("my-voice-agent", "--name", help="VoiceAgent name (DNS label)"),
    image: str | None = typer.Option(
        None,
        "--image",
        help=f"Container image (defaults to {DEFAULT_RUNNER_IMAGE} with bot_file = 'bot.py')",
    ),
    transport: TransportType = typer.Option(
        TransportType.LIVEKIT,
        "--transport",
        help="Default media transport (livekit, smallwebrtc, websocket, daily, sip, moq)",
    ),
    profile: str = typer.Option(
        "agent-1x",
        "--profile",
        help="Compute profile (agent-1x, agent-2x, agent-3x, agent-gpu-small)",
    ),
    min_agents: int = typer.Option(1, "--min-agents", help="Pre-warmed idle pods"),
    max_agents: int = typer.Option(10, "--max-agents", help="Max concurrent pods"),
    output: Path = typer.Option(DEFAULT_DEPLOY_CONFIG, "--output", "-f", "--file"),
    config_only: bool = typer.Option(
        False, "--config-only", help="Only generate voiceplane.toml without starter project files"
    ),
    interactive: bool | None = typer.Option(
        None,
        "--interactive/--no-interactive",
        help="Prompt for project settings interactively (auto-enabled on TTY with no flags)",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing voiceplane.toml file"),
) -> None:
    """Scaffold a Voiceplane project (`voiceplane.toml`, `bot.py`, `Dockerfile`, `.env.example`)."""
    if output.exists() and not force:
        err_console.print(
            f"[red]Refusing to overwrite existing {escape(str(output))} "
            "(pass --force to overwrite).[/red]"
        )
        raise typer.Exit(1)

    explicit_flags = any(
        ctx.get_parameter_source(p) == ParameterSource.COMMANDLINE
        for p in (
            "name",
            "image",
            "transport",
            "profile",
            "min_agents",
            "max_agents",
            "config_only",
        )
    )
    should_prompt = (
        interactive
        if interactive is not None
        else (
            not explicit_flags
            and _output_format == OutputFormat.RICH
            and sys.stdin.isatty()
            and sys.stdout.isatty()
        )
    )
    if should_prompt:
        name = typer.prompt("Agent name (DNS label)", default=name).strip() or name
        chosen_transport = (
            typer.prompt(
                "Default transport (livekit/smallwebrtc/websocket/daily/sip/moq)",
                default=transport.value,
            )
            .strip()
            .lower()
        )
        try:
            transport = TransportType(chosen_transport)
        except ValueError as exc:
            raise typer.BadParameter(f"Unsupported transport '{chosen_transport}'") from exc
        profile = typer.prompt("Compute profile", default=profile).strip() or profile
        img_input = typer.prompt(
            "Container image (leave empty to deploy inline bot.py on runner-base)",
            default=image or "",
        ).strip()
        image = img_input or None
        min_agents = typer.prompt("Minimum warm pods (min_agents)", default=min_agents, type=int)
        max_agents = typer.prompt(
            "Maximum concurrent pods (max_agents)", default=max_agents, type=int
        )

    resolved_image = image.strip() if image and image.strip() else DEFAULT_RUNNER_IMAGE
    use_bot_file = image is None or resolved_image == DEFAULT_RUNNER_IMAGE
    bot_file_line = (
        f"bot_file = {_toml_quote('bot.py')}"
        if use_bot_file
        else f"# bot_file = {_toml_quote('bot.py')}"
    )

    content = f"""agent_name = {_toml_quote(name)}
image = {_toml_quote(resolved_image)}
{bot_file_line}
agent_profile = {_toml_quote(profile)}
# secret_sets = ["ai-keys"]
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
default = {_toml_quote(transport.value)}
"""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding="utf-8")
    created_files: list[str] = [str(output)]

    if not config_only:
        target_dir = output.parent
        scaffolds = (
            (target_dir / "bot.py", _STARTER_BOT_PY),
            (target_dir / "Dockerfile", _STARTER_DOCKERFILE),
            (target_dir / ".env.example", _STARTER_ENV_EXAMPLE),
        )
        for path_item, template in scaffolds:
            if not path_item.exists():
                path_item.write_text(template, encoding="utf-8")
                created_files.append(str(path_item))

    summary = ", ".join(created_files)
    _emit_message(
        f"Created {summary}",
        f"[green]Initialized Voiceplane project:[/green] {_safe(summary)}",
        data={
            "path": str(output),
            "agentName": name,
            "image": resolved_image,
            "profile": profile,
            "transport": transport.value,
            "botFile": "bot.py" if use_bot_file else None,
            "createdFiles": created_files,
        },
    )


def _normalize_dev_target(raw_target: str | None, config_file: Path) -> tuple[str, Path]:
    chosen = (raw_target or "").strip()
    if not chosen and config_file.is_file():
        try:
            with config_file.open("rb") as f:
                raw_cfg = tomllib.load(f)
            cfg_bot_file = raw_cfg.get("bot_file")
            if isinstance(cfg_bot_file, str) and cfg_bot_file.strip():
                bot_path = Path(cfg_bot_file.strip())
                if not bot_path.is_absolute():
                    bot_path = (config_file.parent / bot_path).resolve()
                chosen = f"{bot_path}:bot"
        except Exception:
            pass
    if not chosen:
        chosen = "bot:bot"

    mod_part, sep, fn_part = chosen.partition(":")
    func_name = fn_part.strip() if sep and fn_part.strip() else "bot"
    if mod_part.endswith(".py") or "/" in mod_part or "\\" in mod_part:
        resolved_path = Path(mod_part).expanduser().resolve()
        parent = str(resolved_path.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        return f"{resolved_path.stem}:{func_name}", resolved_path.parent

    cwd = Path.cwd()
    cwd_str = str(cwd)
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)
    return f"{mod_part}:{func_name}", cwd


@app.command("dev")
def dev(
    target: str | None = typer.Argument(
        None,
        help="Bot entrypoint ('module:func' or 'bot.py'; defaults to voiceplane.toml or 'bot:bot')",
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Local bind host"),
    port: int = typer.Option(8080, "--port", "-p", min=1, max=65535, help="Local bind port"),
    reload: bool = typer.Option(
        True,
        "--reload/--no-reload",
        help="Watch Python files and auto-reload the local bot server on edits",
    ),
    env_file: Path = typer.Option(
        Path(".env"), "--env-file", help="Load KEY=VALUE pairs into environment if present"
    ),
    config_file: Path = typer.Option(
        DEFAULT_DEPLOY_CONFIG,
        "-f",
        "--file",
        help="Optional voiceplane.toml for bot_file and [env]",
    ),
) -> None:
    """Run a local Voiceplane runner dev server with hot-reload and Voice Playground (/dev)."""
    if env_file.is_file():
        for k, v in _parse_env_lines(env_file.read_text(encoding="utf-8")).items():
            if k and k not in os.environ:
                os.environ[k] = v

    if config_file.is_file():
        try:
            with config_file.open("rb") as f:
                raw_cfg = tomllib.load(f)
            env_tbl = raw_cfg.get("env")
            if isinstance(env_tbl, dict):
                for k, v in env_tbl.items():
                    os.environ.setdefault(str(k), str(v))
        except Exception:
            pass

    resolved_target, watch_dir = _normalize_dev_target(target, config_file)

    try:
        import voiceplane_runner  # noqa: F401
    except ImportError as exc:
        err_console.print(
            "[red]voiceplane-runner is not installed.[/red] "
            "Install it with: [bold]uv pip install voiceplane-runner[/bold]"
        )
        raise typer.Exit(1) from exc

    dev_mod: Any = None
    try:
        import voiceplane_runner.dev as _dev_mod

        dev_mod = _dev_mod
    except ImportError:
        dev_mod = None

    run_dev_fn = getattr(dev_mod, "run_dev_server", None) if dev_mod is not None else None
    if callable(run_dev_fn):
        run_dev_fn(target=resolved_target, host=host, port=port)
        return

    import uvicorn
    from voiceplane_runner.server import AgentRunner, create_runner_app, load_bot_entrypoint

    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    # Validate entrypoint upfront so broken imports/typos fail immediately before uvicorn starts.
    bot_fn, prewarm_fn, register_routes_fn = load_bot_entrypoint(resolved_target)

    create_dev_app_fn = (
        getattr(dev_mod, "create_dev_runner_app", None) if dev_mod is not None else None
    )
    has_reload_factory = callable(getattr(dev_mod, "create_dev_app_from_env", None))
    if reload and has_reload_factory:
        os.environ["VOICEPLANE_DEV_BOT_TARGET"] = resolved_target
        os.environ["VOICEPLANE_DEV_SYS_PATH"] = str(watch_dir)
        console.print(
            f"[green]Starting Voiceplane Local Voice Playground (hot-reload)[/green] "
            f"target={_safe(resolved_target)} url=http://{_safe(display_host)}:{port}/dev "
            f"watch={_safe(watch_dir)}"
        )
        uvicorn.run(
            "voiceplane_runner.dev:create_dev_app_from_env",
            factory=True,
            host=host,
            port=port,
            log_level="info",
            reload=True,
            reload_dirs=[str(watch_dir)],
            reload_includes=["*.py"],
        )
        return

    runner_inst = AgentRunner(
        bot_fn=bot_fn,
        prewarm_fn=prewarm_fn,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    if callable(create_dev_app_fn):
        console.print(
            f"[green]Starting Voiceplane Local Voice Playground[/green] "
            f"target={_safe(resolved_target)} url=http://{_safe(display_host)}:{port}/dev"
        )
        runner_app = create_dev_app_fn(runner_inst, register_routes_fn=register_routes_fn)
    else:
        console.print(
            f"[green]Starting Voiceplane local runner[/green] "
            f"target={_safe(resolved_target)} url=http://{_safe(display_host)}:{port}"
        )
        runner_app = create_runner_app(runner_inst, register_routes_fn=register_routes_fn)
    uvicorn.run(runner_app, host=host, port=port, log_level="info")


@app.command()
def deploy(
    config_file: Path = typer.Option(DEFAULT_DEPLOY_CONFIG, "-f", "--file"),
    agent_name: str | None = typer.Option(None, "--name", help="Override agent name"),
    image: str | None = typer.Option(None, "--image", help="Override container image"),
    bot_file: Path | None = typer.Option(
        None, "--bot-file", help="Upload Python bot.py source into a managed ConfigMap"
    ),
    clear_bot_code: bool = typer.Option(
        False,
        "--clear-bot-code",
        help="Remove inline bot.py ConfigMap when switching back to a custom image",
    ),
    min_agents: int | None = typer.Option(None, "--min-agents"),
    max_agents: int | None = typer.Option(None, "--max-agents"),
    profile: str | None = typer.Option(None, "--profile"),
    secret_set: list[str] | None = typer.Option(
        None, "--secrets", help="Attach a cluster-local Secret set (repeatable)"
    ),
    image_pull_secret: list[str] | None = typer.Option(
        None,
        "--credentials",
        "-c",
        "--image-pull-secrets",
        help="Attach a dockerconfigjson image pull secret (repeatable)",
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
    note: str = typer.Option("", "--note", help="Revision note recorded in deploy history"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print VoiceAgent CRD YAML only"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Skip interactive update confirmation and force a fresh rolling update",
    ),
) -> None:
    """Deploy or update a VoiceAgent from voiceplane.toml or CLI flags."""
    if bot_file is not None and clear_bot_code:
        raise typer.BadParameter("Cannot pass both --bot-file and --clear-bot-code")

    cli_bot_code = _read_bot_file_arg(bot_file) if bot_file is not None else None
    bot_code: str | None = None

    if config_file.exists():
        try:
            peeked_name = agent_name or peek_deploy_agent_name(config_file)
        except Exception as exc:
            raise typer.BadParameter(str(exc), param_hint="--file") from exc
        existing_spec = (
            _try_fetch_existing_agent_spec(peeked_name, namespace)
            if (peeked_name and not dry_run)
            else None
        )
        try:
            loaded = load_deploy_toml(
                config_file,
                existing_spec=existing_spec,
                allow_missing_image=bool(image or cli_bot_code is not None),
            )
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--file") from exc
        name, spec = loaded.name, loaded.spec
        bot_code = loaded.bot_code
    else:
        if not agent_name or (not image and cli_bot_code is None):
            err_console.print(
                f"[red]Provide {escape(str(config_file))} or --name with --image / --bot-file[/red]"
            )
            raise typer.Exit(2)
        name = agent_name
        existing_spec = _try_fetch_existing_agent_spec(name, namespace) if not dry_run else None
        raw_base = dict(existing_spec) if existing_spec else {}
        if image:
            raw_base["image"] = image
        elif not raw_base.get("image"):
            raw_base["image"] = ""
        spec = _build_spec_allowing_empty_image(raw_base, has_bot_code=cli_bot_code is not None)

    if agent_name:
        name = agent_name
    if cli_bot_code is not None:
        bot_code = cli_bot_code
    if clear_bot_code:
        bot_code = None
        spec.codeConfigMap = None
        spec.codeSha256 = None
    if image:
        spec.image = image
    if clear_bot_code and not spec.image:
        raise typer.BadParameter(
            "Provide --image (or set image in voiceplane.toml) when using --clear-bot-code"
        )
    if profile:
        spec.agentProfile = profile
    for sec in secret_set or []:
        if sec and sec not in spec.secretRefs:
            spec.secretRefs.append(sec)
    for pull_sec in image_pull_secret or []:
        if pull_sec and pull_sec not in spec.imagePullSecrets:
            spec.imagePullSecrets.append(pull_sec)
    if min_agents is not None or max_agents is not None:
        spec.scaling = ScalingSpec(
            minAgents=min_agents if min_agents is not None else spec.scaling.minAgents,
            maxAgents=max_agents if max_agents is not None else spec.scaling.maxAgents,
            cooldownSeconds=spec.scaling.cooldownSeconds,
            reusePolicy=spec.scaling.reusePolicy,
            coldStartTimeoutSeconds=spec.scaling.coldStartTimeoutSeconds,
        )
    if force and not dry_run:
        spec.rolloutNonce = secrets.token_hex(4)

    target_ns = _configured_namespace(namespace)
    if dry_run:
        manifest = to_crd_manifest(name, spec, namespace=target_ns or DEFAULT_NAMESPACE)
        if _output_format == OutputFormat.JSON:
            _emit_json(manifest)
        else:
            sys.stdout.write(yaml.safe_dump(manifest, sort_keys=False))
        return

    if (
        existing_spec is not None
        and not force
        and _output_format == OutputFormat.RICH
        and sys.stdin.isatty()
        and sys.stdout.isatty()
        and not typer.confirm(f"Update existing agent '{name}'?", default=True)
    ):
        console.print("[yellow]Deployment cancelled.[/yellow]")
        raise typer.Exit(0)

    body: dict[str, object] = {"name": name, "spec": spec.model_dump(mode="json")}
    if target_ns:
        body["namespace"] = target_ns
    if bot_code is not None:
        body["botCode"] = bot_code
    if clear_bot_code:
        body["clearBotCode"] = True
    effective_note = note.strip() or ("Forced deploy via CLI" if force else "")
    if effective_note:
        body["note"] = effective_note
    if name in _FETCHED_GENERATIONS:
        body["expectedGeneration"] = _FETCHED_GENERATIONS[name]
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
    item = _api("get", f"/v1/agents/{_seg(name)}", params=_ns_params(namespace)).json()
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
    kv_rows: list[tuple[str, Any]] = [
        ("Name", item.get("name", name)),
        ("Namespace", item.get("namespace", "-")),
        ("Phase", item.get("phase", "-")),
    ]
    if item.get("statusMessage"):
        kv_rows.append(("Status Message", item["statusMessage"]))
    kv_rows.extend(
        (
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
        )
    )
    _print_kv(
        f"Agent: {sanitize_terminal_text(item.get('name', name))}",
        kv_rows,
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
    rows = _api("get", f"/v1/agents/{_seg(name)}/revisions", params=params).json()
    _print_table(
        f"Revisions: {sanitize_terminal_text(name)}",
        ("#", "Revision", "State", "Image", "Created By", "Created At", "Note"),
        (
            (
                r.get("revisionNumber", "-"),
                r.get("revision", "-"),
                "current" if r.get("isCurrent") else ("canary" if r.get("isCanary") else "-"),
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
        f"/v1/agents/{_seg(name)}/rollback",
        params=_ns_params(namespace),
        json={"revision": revision, "note": note},
        timeout=15.0,
    ).json()
    _emit_message(
        f"Rolled back '{data['name']}' to revision {data['revision']}",
        f"[green]Rolled back '{_safe(data['name'])}'[/green] -> revision {_safe(data['revision'])}",
        data=data,
    )


@agent_app.command("restart")
def agent_restart(
    name: str,
    note: str = typer.Option("", "--note", help="Optional audit/rollout note"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Trigger a zero-downtime warm-pool rolling restart (e.g. after external secret updates)."""
    payload: dict[str, Any] = {"note": note} if note.strip() else {}
    data = _api(
        "post",
        f"/v1/agents/{_seg(name)}/restart",
        params=_ns_params(namespace),
        json=payload,
        timeout=15.0,
    ).json()
    rev = data.get("revision", "-") if isinstance(data, dict) else "-"
    resolved_name = data.get("name", name) if isinstance(data, dict) else name
    _emit_message(
        f"Triggered rolling restart for '{resolved_name}' (revision={rev})",
        f"[green]Triggered rolling restart for '{_safe(resolved_name)}'[/green] "
        f"(revision={_safe(rev)})",
        data=data,
    )


@agent_app.command("canary")
def agent_canary(
    name: str,
    weight: int | None = typer.Option(
        None, "--weight", "-w", min=0, max=100, help="Canary traffic percentage (0 aborts canary)"
    ),
    revision: str | None = typer.Option(
        None, "--revision", "-r", help="Target an existing revision hash for canary traffic"
    ),
    bot_file: Path | None = typer.Option(
        None, "--bot-file", help="Deploy a new canary revision from a local bot.py file"
    ),
    image: str | None = typer.Option(
        None, "--image", help="Deploy a new canary revision using a container image"
    ),
    promote: bool = typer.Option(
        False, "--promote", help="Promote the active canary rollout to 100% stable"
    ),
    abort: bool = typer.Option(
        False, "--abort", help="Abort the active canary rollout (100% traffic back to stable)"
    ),
    note: str = typer.Option("", "--note", help="Optional canary release note"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Inspect, start/adjust (`--weight`), abort (`--abort`), or promote (`--promote`) a canary."""
    if promote and abort:
        raise typer.BadParameter("Cannot pass both --promote and --abort")
    if promote and weight is not None:
        raise typer.BadParameter("Cannot pass both --promote and --weight")
    if abort:
        if weight is not None or revision or bot_file is not None or image:
            raise typer.BadParameter(
                "Cannot combine --abort with --weight, --revision, --bot-file, or --image"
            )
        weight = 0

    if promote:
        data = _api(
            "post",
            f"/v1/agents/{_seg(name)}/canary/promote",
            params=_ns_params(namespace),
            timeout=15.0,
        ).json()
        rev = data.get("revision", "-") if isinstance(data, dict) else "-"
        _emit_message(
            f"Promoted canary for '{name}' to 100% stable (revision={rev})",
            f"[green]Promoted canary for '{_safe(name)}' to 100% stable[/green] "
            f"(revision={_safe(rev)})",
            data=data,
        )
        return

    if weight is None:
        if revision or bot_file is not None or image:
            raise typer.BadParameter("Pass --weight <0-100> when configuring a canary rollout")
        status_data = _api(
            "get", f"/v1/agents/{_seg(name)}/canary", params=_ns_params(namespace)
        ).json()
        stable_m = status_data.get("stableMetrics") or {}
        canary_m = status_data.get("canaryMetrics") or {}
        _print_kv(
            f"Canary Status: {sanitize_terminal_text(name)}",
            (
                ("Agent", status_data.get("agentName", name)),
                ("Namespace", status_data.get("namespace", "-")),
                ("Active", "yes" if status_data.get("active") else "no"),
                ("Stable Revision", status_data.get("stableRevision", "-")),
                ("Canary Revision", status_data.get("canaryRevision") or "-"),
                ("Weight (%)", status_data.get("weight", 0)),
                ("Canary Image", status_data.get("canaryImage") or "-"),
                ("Note", status_data.get("canaryNote") or "-"),
                (
                    "Stable Sessions / Error Rate",
                    f"{stable_m.get('totalSessions', 0)} / {stable_m.get('errorRate', 0.0):.1%}",
                ),
                (
                    "Canary Sessions / Error Rate",
                    f"{canary_m.get('totalSessions', 0)} / {canary_m.get('errorRate', 0.0):.1%}",
                ),
            ),
            raw_data=status_data,
        )
        return

    if revision and (bot_file is not None or image):
        raise typer.BadParameter("Pass either --revision or --image/--bot-file, not both")

    req_body: dict[str, Any] = {"weight": weight}
    if note.strip():
        req_body["note"] = note.strip()

    if weight > 0:
        if revision:
            req_body["revision"] = revision
        elif bot_file is not None or image:
            canary_code = _read_bot_file_arg(bot_file) if bot_file is not None else None
            base_spec = _try_fetch_existing_agent_spec(name, namespace) or {}
            base_spec.pop("canary", None)
            if image:
                base_spec["image"] = image
            elif not base_spec.get("image"):
                base_spec["image"] = "" if canary_code is not None else DEFAULT_RUNNER_IMAGE
            candidate = _build_spec_allowing_empty_image(
                base_spec, has_bot_code=canary_code is not None
            )
            req_body["spec"] = candidate.model_dump(mode="json")
            if canary_code is not None:
                req_body["botCode"] = canary_code

    data = _api(
        "put",
        f"/v1/agents/{_seg(name)}/canary",
        params=_ns_params(namespace),
        json=req_body,
        timeout=15.0,
    ).json()
    if weight == 0:
        _emit_message(
            f"Aborted canary rollout for '{name}' (100% traffic on stable)",
            f"[yellow]Aborted canary rollout for '{_safe(name)}'[/yellow] (100% stable)",
            data=data,
        )
    else:
        canary_info = (
            ((data.get("spec") or {}).get("canary") or {}) if isinstance(data, dict) else {}
        )
        c_rev = canary_info.get("revision") or revision or "-"
        _emit_message(
            f"Updated canary for '{name}' -> weight={weight}% (canary_rev={c_rev})",
            f"[green]Updated canary for '{_safe(name)}'[/green] -> "
            f"weight={weight}% (canary_rev={_safe(c_rev)})",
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
        f"/v1/agents/{_seg(name)}/scale",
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
    canary: str | None = typer.Option(
        None, "--canary", help="Force routing track via X-Voiceplane-Canary (stable or canary)"
    ),
    record: bool | None = typer.Option(
        None, "--record/--no-record", help="Override automatic session audio recording"
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Start an on-demand session via POST /v1/public/{agent}/start."""
    try:
        parsed_body = json.loads(body_json)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"Invalid JSON for --body: {exc}") from exc
    if canary is not None and canary not in ("stable", "canary"):
        raise typer.BadParameter("--canary must be 'stable' or 'canary'")
    payload: dict[str, object] = {
        "transport": transport.value,
        "createLiveKitRoom": transport == TransportType.LIVEKIT,
        "createDailyRoom": transport == TransportType.DAILY,
        "body": parsed_body,
    }
    if record is not None:
        payload["recordSession"] = record
    headers = _auth_headers(public=True)
    if canary is not None:
        headers["X-Voiceplane-Canary"] = canary
    data = _api(
        "post",
        f"/v1/public/{_seg(name)}/start",
        params=_ns_params(namespace),
        json=payload,
        headers=headers,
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
        pods = _api("get", f"/v1/agents/{_seg(agent)}/pods", params=_ns_params(namespace)).json()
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
    stream_ndjson = _output_format == OutputFormat.JSON and follow
    headers = _auth_headers()
    if headers.get("Authorization"):
        _warn_if_insecure_remote_http(_gateway_base)
    try:
        with httpx.stream(
            "GET",
            f"{_gateway_base}/v1/pods/{_seg(target_pod)}/logs",
            headers=headers,
            params=params,
            timeout=httpx.Timeout(
                connect=10.0, read=None if follow else 30.0, write=10.0, pool=10.0
            ),
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if stream_ndjson:
                    sys.stdout.write(
                        json.dumps({"pod": target_pod, "line": sanitize_terminal_text(line)}) + "\n"
                    )
                    sys.stdout.flush()
                elif _output_format == OutputFormat.JSON:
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
    if _output_format == OutputFormat.JSON and not stream_ndjson:
        _emit_json({"pod": target_pod, "lines": collected})


@agent_app.command("delete")
def agent_delete(
    name: str,
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Delete a VoiceAgent deployment."""
    data = _api("delete", f"/v1/agents/{_seg(name)}", params=_ns_params(namespace)).json()
    _emit_message(
        f"Deleted agent '{name}'",
        f"[yellow]Deleted agent '{_safe(name)}'[/yellow]",
        data={"name": name, **data},
    )


# ---------- Secrets ----------


@secrets_app.command("list")
def secrets_list(
    name: str | None = typer.Argument(None, help="Optional Secret set name to inspect its keys"),
    include_external: bool = typer.Option(
        False,
        "--include-external",
        help="Include externally managed Opaque and dockerconfigjson Secrets in the namespace",
    ),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """List cluster-local Secret sets and image pull secrets (or keys inside a named Secret)."""
    params = _ns_params(namespace)
    if include_external:
        params["includeExternal"] = "true"
    items = _api("get", "/v1/secrets", params=params).json()
    if name:
        matched = [s for s in items if s.get("name") == name]
        if not matched:
            err_console.print(f"[red]Secret '{_safe(name)}' not found.[/red]")
            raise typer.Exit(1)
        sec = matched[0]
        _print_kv(
            f"Secret: {sanitize_terminal_text(sec['name'])}",
            (
                ("Name", sec["name"]),
                ("Namespace", sec.get("namespace", "-")),
                ("Type", sec.get("type", "Opaque")),
                ("Managed", "yes" if sec.get("managed", True) else "no"),
                ("Keys", ", ".join(sec.get("keys") or []) or "-"),
            ),
            raw_data=sec,
        )
        return
    _print_table(
        "Cluster-Local Secrets",
        ("Name", "Namespace", "Type", "Keys"),
        ((s["name"], s.get("namespace", "-"), s["type"], ", ".join(s["keys"])) for s in items),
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
            try:
                data.update(_parse_env_lines(env_path.read_text(encoding="utf-8")))
            except OSError as exc:
                raise typer.BadParameter(
                    f"Could not read file '{env_file}': {exc}", param_hint="--file"
                ) from exc
    for spec in from_file or []:
        if "=" not in spec:
            raise typer.BadParameter(f"Expected KEY=PATH for --from-file, got: {spec}")
        k, path = spec.split("=", 1)
        key_name = k.strip()
        if not key_name:
            raise typer.BadParameter(
                f"Secret key name must not be empty for --from-file: {spec}",
                param_hint="--from-file",
            )
        src_path = Path(path).expanduser()
        try:
            data[key_name] = src_path.read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise typer.BadParameter(
                f"Could not read file '{path}' for --from-file: {exc}",
                param_hint="--from-file",
            ) from exc
    for k in keys:
        data[k] = _read_secret_value(k, allow_stdin=len(keys) == 1 and env_file != "-")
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
    data = _api(
        "delete", f"/v1/secrets/{_seg(name)}/keys/{_seg(key)}", params=_ns_params(namespace)
    ).json()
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
    data = _api("delete", f"/v1/secrets/{_seg(name)}", params=_ns_params(namespace)).json()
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
    if not password:
        raise typer.BadParameter("Registry password must not be empty")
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
    search: str | None = typer.Option(None, "--search", help="Filter by session ID, agent, or pod"),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """List active and historical agent sessions."""
    params: dict[str, Any] = {
        "limit": limit,
        **{k: v for k, v in {"agent": agent, "status": status, "search": search}.items() if v},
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
        data = _api("get", f"/v1/sessions/{_seg(session_id)}/timeline").json()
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
                ("Turns", summary.get("turnCount", summary.get("totalTurns", "-"))),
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
                        e.get("actor", e.get("role", "-")),
                        (
                            e.get("text")
                            or (e.get("payload") or {}).get("toolName")
                            or e.get("title")
                            or e.get("summary")
                            or ""
                        ),
                    )
                    for e in events
                ),
                raw_data=events,
            )
        return

    s = _api("get", f"/v1/sessions/{_seg(session_id)}").json()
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
    data = _api("post", f"/v1/sessions/{_seg(session_id)}/stop").json()
    _emit_message(
        f"Stopped session {session_id}",
        f"[yellow]Stopped session {_safe(session_id)}[/yellow]",
        data={"sessionId": session_id, **data},
    )


@sessions_app.command("dialout")
def sessions_dialout(
    agent_name: str,
    to_number: str = typer.Option(..., "--to", help="Destination E.164 number or SIP URI"),
    from_number: str | None = typer.Option(None, "--from", help="Caller ID / source number"),
    provider: DialoutProvider = typer.Option(
        DialoutProvider.LIVEKIT_SIP,
        "--provider",
        help="Outbound telephony provider: livekit_sip, twilio, telnyx, or sip",
    ),
    trunk_id: str | None = typer.Option(
        None, "--trunk-id", help="LiveKit outbound SIP trunk ID (when --provider livekit_sip)"
    ),
    secret_ref: str | None = typer.Option(
        None, "--secret-ref", help="Optional K8s Secret name holding carrier credentials"
    ),
    record: bool | None = typer.Option(
        None, "--record/--no-record", help="Override automatic session audio recording"
    ),
    body_json: str = typer.Option("{}", "--body", help="Custom JSON context passed to bot(args)"),
    namespace: str | None = typer.Option(None, "-n", "--namespace"),
) -> None:
    """Place an outbound PSTN/SIP call handled by a warm Voiceplane agent pod."""
    try:
        parsed_body = json.loads(body_json)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"Invalid JSON for --body: {exc}") from exc
    if not isinstance(parsed_body, dict):
        raise typer.BadParameter("--body must be a JSON object")

    payload: dict[str, Any] = {
        "toNumber": to_number,
        "provider": provider.value,
        "body": parsed_body,
    }
    if from_number:
        payload["fromNumber"] = from_number
    if trunk_id:
        payload["sipTrunkId"] = trunk_id
    if secret_ref:
        payload["secretRef"] = secret_ref
    if record is not None:
        payload["recordSession"] = record

    data = _api(
        "post",
        f"/v1/agents/{_seg(agent_name)}/dialout",
        params=_ns_params(namespace),
        json=payload,
        timeout=30.0,
    ).json()
    sess_id = data.get("sessionId") or "-"
    status_val = data.get("status", "dialing")
    _emit_message(
        f"Dialing {to_number} via {provider.value} for agent '{agent_name}' "
        f"(session={sess_id}, status={status_val})",
        f"[green]Dialing {_safe(to_number)}[/green] via {_safe(provider.value)} "
        f"for '{_safe(agent_name)}' (session={_safe(sess_id)}, status={_safe(status_val)})",
        data=data,
    )


@sessions_app.command("transfer")
def sessions_transfer(
    session_id: str,
    transfer_to: str = typer.Option(
        ..., "--to", help="Destination phone number or SIP URI to transfer the call to"
    ),
    mode: TransferMode = typer.Option(
        TransferMode.COLD, "--mode", help="Transfer mode: cold (REFER/redirect) or warm"
    ),
    play_dialtone: bool = typer.Option(
        False,
        "--play-dialtone",
        "--dialtone",
        help="Play audible dialtone to caller during transfer",
    ),
    participant_identity: str | None = typer.Option(
        None, "--participant", help="Specific SIP participant identity in LiveKit room"
    ),
) -> None:
    """Transfer an active PSTN/SIP voice session to another phone number or SIP endpoint."""
    payload: dict[str, Any] = {
        "transferTo": transfer_to,
        "mode": mode.value,
    }
    if play_dialtone:
        payload["playDialtone"] = True
    if participant_identity:
        payload["participantIdentity"] = participant_identity

    data = _api(
        "post",
        f"/v1/sessions/{_seg(session_id)}/transfer",
        json=payload,
        timeout=20.0,
    ).json()
    _emit_message(
        f"Transferred session {session_id} to {transfer_to} (mode={mode.value})",
        f"[green]Transferred session {_safe(session_id)}[/green] -> "
        f"{_safe(transfer_to)} (mode={_safe(mode.value)})",
        data=data,
    )


@sessions_app.command("dtmf")
def sessions_dtmf(
    session_id: str,
    digits: str = typer.Option(..., "--digits", help="DTMF digits to inject (0-9, *, #, A-D, w/W)"),
) -> None:
    """Inject outbound DTMF tones into an active session."""
    data = _api(
        "post",
        f"/v1/sessions/{_seg(session_id)}/dtmf",
        json={"digits": digits},
        timeout=15.0,
    ).json()
    _emit_message(
        f"Sent DTMF '{digits}' to session {session_id}",
        f"[green]Sent DTMF '{_safe(digits)}'[/green] to session {_safe(session_id)}",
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
    data = _api("delete", f"/v1/api-keys/{_seg(key_id)}").json()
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
    """Delete a project, its agents/secrets/recordings/data, and its managed K8s Namespace."""
    data = _api("delete", f"/v1/projects/{_seg(project_id)}").json()
    ns_deleted = data.get("namespaceDeleted")
    suffix = f" (namespaceDeleted={ns_deleted})" if ns_deleted is not None else ""
    _emit_message(
        f"Deleted project {project_id}{suffix}",
        f"[yellow]Deleted project {_safe(project_id)}[/yellow]{_safe(suffix)}",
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
    data = _api("post", f"/v1/webhooks/{_seg(webhook_id)}/test", timeout=15.0).json()
    if _output_format == OutputFormat.JSON:
        _emit_json(data)
    elif _output_format == OutputFormat.PLAIN:
        _print_kv("Webhook Test", ((k, v) for k, v in data.items()), raw_data=data)
    else:
        console.print_json(data=data)


@webhooks_app.command("deliveries")
def webhooks_deliveries(
    webhook_id: str,
    limit: int = typer.Option(50, "--limit", min=1, max=500),
) -> None:
    """List recent delivery attempts for a webhook."""
    rows = _api(
        "get", f"/v1/webhooks/{_seg(webhook_id)}/deliveries", params={"limit": limit}
    ).json()
    _print_table(
        f"Webhook Deliveries: {sanitize_terminal_text(webhook_id)}",
        ("ID", "Event", "Status", "Attempts", "Success", "Error", "Created At"),
        (
            (
                str(r.get("id", ""))[:12],
                r.get("eventType", "-"),
                r.get("statusCode") if r.get("statusCode") is not None else "-",
                r.get("attempts", 1),
                "yes" if r.get("success") else "no",
                r.get("error") or "",
                r.get("createdAt", "-"),
            )
            for r in rows
        ),
        raw_data=rows,
    )


@webhooks_app.command("delete")
def webhooks_delete(webhook_id: str) -> None:
    """Delete a configured event webhook."""
    data = _api("delete", f"/v1/webhooks/{_seg(webhook_id)}").json()
    _emit_message(
        f"Deleted webhook {webhook_id}",
        f"[yellow]Deleted webhook {_safe(webhook_id)}[/yellow]",
        data={"id": webhook_id, **data},
    )


# ---------- Audit Logs & Analytics ----------


@audit_app.command("list")
def audit_list(
    action: str | None = typer.Option(None, "--action"),
    actor: str | None = typer.Option(None, "--actor"),
    resource_type: str | None = typer.Option(None, "--resource-type"),
    namespace: str | None = typer.Option(
        None,
        "-n",
        "--namespace",
        help="Organization namespace (required for org admins; optional for system_admin)",
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=2000),
) -> None:
    """List immutable audit log entries (admin+ for org, system_admin cluster-wide)."""
    params: dict[str, object] = {"limit": limit, **_ns_params(namespace)}
    if action:
        params["action"] = action
    if actor:
        params["actor"] = actor
    if resource_type:
        params["resource_type"] = resource_type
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


@audit_app.command("export")
def audit_export(
    fmt: str = typer.Option("csv", "--format", help="Export format: csv or json"),
    action: str | None = typer.Option(None, "--action"),
    actor: str | None = typer.Option(None, "--actor"),
    resource_type: str | None = typer.Option(None, "--resource-type"),
    namespace: str | None = typer.Option(
        None,
        "-n",
        "--namespace",
        help="Organization namespace (required for org admins; optional for system_admin)",
    ),
    limit: int | None = typer.Option(None, "--limit", min=1),
    output_file: Path | None = typer.Option(
        None, "--output-file", help="Write export to a file instead of stdout"
    ),
) -> None:
    """Export immutable audit logs as CSV or JSON (admin+ for org, system_admin cluster-wide)."""
    if fmt not in ("csv", "json"):
        raise typer.BadParameter("--format must be 'csv' or 'json'")
    params: dict[str, object] = {"format": fmt, **_ns_params(namespace)}
    if action:
        params["action"] = action
    if actor:
        params["actor"] = actor
    if resource_type:
        params["resource_type"] = resource_type
    if limit is not None:
        params["limit"] = limit
    resp = _api("get", "/v1/audit-logs/export", params=params, timeout=60.0)
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_bytes(resp.content)
        _emit_message(
            f"Exported audit logs ({fmt}) to {output_file}",
            f"[green]Exported audit logs ({_safe(fmt)})[/green] -> {_safe(output_file)}",
            data={"path": str(output_file), "format": fmt, "bytes": len(resp.content)},
        )
        return
    sys.stdout.write(resp.text)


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
