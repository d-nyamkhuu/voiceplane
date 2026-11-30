"""CLI: image-less --bot-file deploys and canaries, insecure-HTTP warnings, credential
verification and secret input."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner
from voiceplane_cli import main as cli
from voiceplane_cli.config import CLIConfig, load_cli_config, save_cli_config
from voiceplane_common.models import AgentCanaryRequest, AgentUpsertRequest

cli_runner = CliRunner()


class _FakeCliResp:
    def __init__(
        self,
        payload: Any = None,
        *,
        status_code: int = 200,
        cookies: dict[str, str] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.cookies = cookies or {}
        self.headers: dict[str, str] = {}
        self._lines = lines or []
        self.text = json.dumps(payload) if payload is not None else ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("GET", "http://test")
            resp = httpx.Response(self.status_code, request=req, text=self.text)
            raise httpx.HTTPStatusError("error", request=req, response=resp)

    def json(self) -> Any:
        return self._payload

    def iter_lines(self):  # noqa: ANN201
        yield from self._lines


@pytest.fixture
def isolated_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    cfg_path = tmp_path / "voiceplane" / "config.toml"
    monkeypatch.setenv("VOICEPLANE_CONFIG", str(cfg_path))
    monkeypatch.setattr(cli, "_INSECURE_HTTP_WARNED", set())
    monkeypatch.setattr(cli, "_FETCHED_GENERATIONS", {})
    for var in (
        "VOICEPLANE_URL",
        "VOICEPLANE_NAMESPACE",
        "VOICEPLANE_PRIVATE_API_KEY",
        "VOICEPLANE_PUBLIC_API_KEY",
        "VOICEPLANE_OUTPUT",
    ):
        monkeypatch.delenv(var, raising=False)
    return cfg_path


# ------------------------------------------------------ image-less --bot-file deploys


def test_cli_imageless_bot_file_deploy_and_canary_validate_against_gateway_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_cli: Path
) -> None:
    bot_py = tmp_path / "bot.py"
    bot_py.write_text("async def bot(args):\n    pass\n", encoding="utf-8")
    toml_path = tmp_path / "voiceplane.toml"
    toml_path.write_text('agent_name = "inline-bot"\nbot_file = "bot.py"\n', encoding="utf-8")

    posted: list[tuple[str, str, dict[str, Any]]] = []

    def fake_get(url: str, **_kw: Any) -> _FakeCliResp:
        return _FakeCliResp({}, status_code=404)

    def fake_post(url: str, **kw: Any) -> _FakeCliResp:
        posted.append(("POST", url, kw["json"]))
        return _FakeCliResp(
            {
                "name": kw["json"]["name"],
                "namespace": "voiceplane-agents",
                "revision": "rev1234567",
                "spec": {"scaling": {"minAgents": 0, "maxAgents": 10}},
            }
        )

    def fake_put(url: str, **kw: Any) -> _FakeCliResp:
        posted.append(("PUT", url, kw["json"]))
        return _FakeCliResp(
            {"name": "inline-bot", "spec": {"canary": {"revision": "can1234567", "weight": 20}}}
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "put", fake_put)

    # 1. Deploy from voiceplane.toml with bot_file and NO image.
    r1 = cli_runner.invoke(cli.app, ["-o", "json", "deploy", "-f", str(toml_path)])
    assert r1.exit_code == 0, r1.output
    req1 = AgentUpsertRequest.model_validate(posted[-1][2])
    assert req1.spec.image == ""
    assert req1.botCode is not None and "def bot" in req1.botCode

    # 2. Deploy via CLI flags (--name + --bot-file, no TOML, no --image).
    r2 = cli_runner.invoke(
        cli.app,
        [
            "-o",
            "json",
            "deploy",
            "-f",
            str(tmp_path / "missing.toml"),
            "--name",
            "flag-bot",
            "--bot-file",
            str(bot_py),
        ],
    )
    assert r2.exit_code == 0, r2.output
    req2 = AgentUpsertRequest.model_validate(posted[-1][2])
    assert req2.name == "flag-bot"
    assert req2.spec.image == ""
    assert req2.botCode is not None

    # 3. Deploy via TOML without image/bot_file combined with --bot-file on CLI.
    minimal_toml = tmp_path / "minimal.toml"
    minimal_toml.write_text('agent_name = "cli-override-bot"\n', encoding="utf-8")
    r3 = cli_runner.invoke(
        cli.app, ["-o", "json", "deploy", "-f", str(minimal_toml), "--bot-file", str(bot_py)]
    )
    assert r3.exit_code == 0, r3.output
    req3 = AgentUpsertRequest.model_validate(posted[-1][2])
    assert req3.spec.image == "" and req3.botCode is not None

    # 4. Canary deploy via --bot-file with NO --image and no existing spec image.
    r4 = cli_runner.invoke(
        cli.app,
        [
            "-o",
            "json",
            "agent",
            "canary",
            "inline-bot",
            "--weight",
            "20",
            "--bot-file",
            str(bot_py),
        ],
    )
    assert r4.exit_code == 0, r4.output
    canary_req = AgentCanaryRequest.model_validate(posted[-1][2])
    assert canary_req.weight == 20
    assert canary_req.spec is not None and canary_req.spec.image == ""
    assert canary_req.botCode is not None


# --------------------------- insecure HTTP warnings and credential verification


def test_insecure_http_warnings_on_login_and_direct_httpx_calls(
    monkeypatch: pytest.MonkeyPatch, isolated_cli: Path
) -> None:
    save_cli_config(CLIConfig(gateway_url="http://remote.example:8000", token="tok-1"))
    warned_urls: list[str] = []
    monkeypatch.setattr(cli, "_warn_if_insecure_remote_http", lambda url: warned_urls.append(url))

    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **_kw: _FakeCliResp(
            {"user": {"email": "a@b.io", "role": "admin"}},
            cookies={"voiceplane_session": "jwt-1"},
        ),
    )
    monkeypatch.setattr(httpx, "get", lambda *_a, **_kw: _FakeCliResp({}, status_code=404))

    @contextmanager
    def fake_stream(*_a: Any, **_kw: Any):  # noqa: ANN202
        yield _FakeCliResp(lines=["hello"])

    monkeypatch.setattr(httpx, "stream", fake_stream)

    # 1. auth login sends password without Authorization header -> must warn!
    save_cli_config(CLIConfig(gateway_url="http://remote.example:8000"))
    r_login = cli_runner.invoke(
        cli.app,
        ["auth", "login", "--email", "a@b.io", "--password-stdin"],
        input="secret-password-123\n",
    )
    assert r_login.exit_code == 0, r_login.output
    assert "http://remote.example:8000" in warned_urls

    # 2. _try_fetch_existing_agent_spec (direct httpx.get) -> must warn!
    warned_urls.clear()
    cli._try_fetch_existing_agent_spec("bot-1", None)
    assert "http://remote.example:8000" in warned_urls

    # 3. agent logs (direct httpx.stream) -> must warn!
    warned_urls.clear()
    r_logs = cli_runner.invoke(cli.app, ["agent", "logs", "pod-1"])
    assert r_logs.exit_code == 0, r_logs.output
    assert "http://remote.example:8000" in warned_urls

    # 4. auth logout (direct httpx.post) -> must warn!
    warned_urls.clear()
    r_out = cli_runner.invoke(cli.app, ["auth", "logout"])
    assert r_out.exit_code == 0, r_out.output
    assert "http://remote.example:8000" in warned_urls


def test_save_credential_verify_checks_candidate_before_saving(
    monkeypatch: pytest.MonkeyPatch, isolated_cli: Path
) -> None:
    """auth use-token/use-key --verify must verify the candidate token (ignoring env var)
    and must NOT clobber existing saved credentials when verification fails."""
    save_cli_config(CLIConfig(gateway_url="https://gw.example", token="good-existing-token"))
    monkeypatch.setenv("VOICEPLANE_PRIVATE_API_KEY", "env-key-that-must-be-ignored")

    seen_auth_headers: list[str] = []

    def fake_get(url: str, **kw: Any) -> _FakeCliResp:
        auth = (kw.get("headers") or {}).get("Authorization", "")
        seen_auth_headers.append(auth)
        if auth == "Bearer bad-candidate":
            return _FakeCliResp({"detail": "Invalid token"}, status_code=401)
        if auth == "Bearer unauth-candidate":
            return _FakeCliResp({"authenticated": False})
        return _FakeCliResp({"authenticated": True, "user": {"email": "ok@example.com"}})

    monkeypatch.setattr(httpx, "get", fake_get)

    # 1. Invalid candidate -> exits 1, sent candidate (NOT env key), config untouched!
    r_bad = cli_runner.invoke(
        cli.app, ["auth", "use-token", "--stdin", "--verify"], input="bad-candidate\n"
    )
    assert r_bad.exit_code == 1
    assert seen_auth_headers[-1] == "Bearer bad-candidate"
    assert load_cli_config().token == "good-existing-token"

    # 2. Optional-auth gateway returning authenticated=False -> rejected, config untouched!
    r_unauth = cli_runner.invoke(
        cli.app, ["auth", "use-key", "--stdin", "--verify"], input="unauth-candidate\n"
    )
    assert r_unauth.exit_code == 1
    assert seen_auth_headers[-1] == "Bearer unauth-candidate"
    assert load_cli_config().token == "good-existing-token"

    # 3. Valid candidate -> verified with explicit candidate header, then persisted!
    r_ok = cli_runner.invoke(
        cli.app, ["auth", "use-token", "--stdin", "--verify"], input="new-valid-token\n"
    )
    assert r_ok.exit_code == 0, r_ok.output
    assert seen_auth_headers[-1] == "Bearer new-valid-token"
    assert load_cli_config().token == "new-valid-token"


# ----------------------------------------------------------------- secret input


def test_cli_secret_input_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_cli: Path
) -> None:
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        httpx,
        "post",
        lambda _url, **kw: (posted.append(kw["json"]), _FakeCliResp({"name": "s1", "keys": []}))[1],
    )

    # 1. --from-file with missing path fails cleanly (no raw FileNotFoundError traceback).
    missing = tmp_path / "does-not-exist.txt"
    r_missing = cli_runner.invoke(
        cli.app, ["secrets", "set", "s1", "--from-file", f"API_KEY={missing}"]
    )
    assert r_missing.exit_code == 2
    assert r_missing.exception is None or isinstance(r_missing.exception, SystemExit)
    assert "Could not read file" in r_missing.output
    assert posted == []

    # 2. Combining --file - with a positional KEY must NOT double-read exhausted stdin as "".
    r_combo = cli_runner.invoke(
        cli.app, ["secrets", "set", "s1", "EXTRA_KEY", "--file", "-"], input="FROM_ENV=1\n"
    )
    assert r_combo.exit_code != 0
    assert posted == []

    # 3. image-pull-secret --password-stdin rejects empty password.
    r_empty = cli_runner.invoke(
        cli.app,
        [
            "secrets",
            "image-pull-secret",
            "regcred",
            "--server",
            "ghcr.io",
            "--username",
            "u",
            "--password-stdin",
        ],
        input="\n",
    )
    assert r_empty.exit_code == 2
    assert "must not be empty" in r_empty.output
    assert posted == []
