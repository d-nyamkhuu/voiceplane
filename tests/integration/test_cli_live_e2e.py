"""Live-HTTP end-to-end smoke tests for the ``voiceplane`` CLI.

Runs the real ``voiceplane`` Typer CLI against a live in-process uvicorn Gateway
(zero mocked HTTP, real TCP sockets, real JWT cookies/headers, real Alembic SQLite
session store, real config file persistence with ``0600`` permissions).
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from typer.testing import CliRunner
from voiceplane_cli.main import app as cli_app

runner = CliRunner()

_ADMIN_EMAIL = "admin@cli-e2e.test"
_ADMIN_PASSWORD = "CliE2EPassword!12345"


def _invoke_json(
    args: list[str],
    *,
    env: dict[str, str],
    input_text: str | None = None,
    expect_exit: int = 0,
) -> Any:
    res = runner.invoke(cli_app, ["-o", "json", *args], env=env, input=input_text)
    assert res.exit_code == expect_exit, (
        f"CLI {args!r} exited {res.exit_code} (expected {expect_exit}).\n"
        f"stdout:\n{res.stdout}\n"
        f"stderr:\n{getattr(res, 'stderr', '')}"
    )
    if expect_exit == 0:
        return json.loads(res.stdout)
    return res.stdout


def test_cli_full_lifecycle_against_live_gateway(
    gateway_app: Callable[..., FastAPI],
    live_server: Callable[..., int],
    tmp_path: Path,
) -> None:
    """Exercise login -> whoami -> secrets -> deploy -> scale -> keys -> sessions -> logout."""
    app = gateway_app(
        auth_mode="enforced",
        cookie_secure=False,
        jwt_secret="cli-live-e2e-jwt-secret-0123456789abcdef",
        admin_email=_ADMIN_EMAIL,
        admin_password=_ADMIN_PASSWORD,
    )
    port = live_server(app)
    base_url = f"http://127.0.0.1:{port}"
    cfg_path = tmp_path / "voiceplane-cli" / "config.toml"

    # Isolate from the host environment so ambient VOICEPLANE_* vars cannot interfere.
    base_env = {
        "VOICEPLANE_CONFIG": str(cfg_path),
        "VOICEPLANE_URL": "",
        "VOICEPLANE_TOKEN": "",
        "VOICEPLANE_PRIVATE_API_KEY": "",
        "VOICEPLANE_PUBLIC_API_KEY": "",
        "VOICEPLANE_NAMESPACE": "",
    }

    # 1. Login over live HTTP -> persists 0600 config.toml with gateway_url & JWT token
    login_data = _invoke_json(
        [
            "--gateway-url",
            base_url,
            "auth",
            "login",
            "--email",
            _ADMIN_EMAIL,
            "--password-stdin",
        ],
        env=base_env,
        input_text=f"{_ADMIN_PASSWORD}\n",
    )
    assert login_data["gatewayUrl"] == base_url
    assert login_data["user"]["email"] == _ADMIN_EMAIL
    assert cfg_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # 2. Subsequent commands pick up gateway_url + token automatically from config.toml
    me = _invoke_json(["auth", "whoami"], env=base_env)
    assert me["authenticated"] is True
    assert me["user"]["email"] == _ADMIN_EMAIL
    assert me["user"]["role"] == "system_admin"
    assert me["gatewayUrl"] == base_url

    # 3. Secrets CRUD: set from .env file -> list -> unset single key -> delete
    env_file = tmp_path / "providers.env"
    env_file.write_text(
        "OPENAI_API_KEY=sk-live-test-123\nDEEPGRAM_API_KEY=dg-live-test-456\n",
        encoding="utf-8",
    )
    sec_set = _invoke_json(
        ["secrets", "set", "cli-ai-keys", "--file", str(env_file)],
        env=base_env,
    )
    assert sec_set["name"] == "cli-ai-keys"
    assert sorted(sec_set["keys"]) == ["DEEPGRAM_API_KEY", "OPENAI_API_KEY"]

    sec_list = _invoke_json(["secrets", "list"], env=base_env)
    assert any(s["name"] == "cli-ai-keys" for s in sec_list)

    _invoke_json(["secrets", "unset", "cli-ai-keys", "DEEPGRAM_API_KEY"], env=base_env)
    sec_list_after = _invoke_json(["secrets", "list"], env=base_env)
    matched = [s for s in sec_list_after if s["name"] == "cli-ai-keys"]
    assert len(matched) == 1 and matched[0]["keys"] == ["OPENAI_API_KEY"]

    # 4. Deploy agent from voiceplane.toml + inline bot.py + attached secret set
    bot_py = tmp_path / "bot.py"
    bot_py.write_text(
        "async def bot(runner_args):\n    await runner_args.cancel_event.wait()\n",
        encoding="utf-8",
    )
    deploy_toml = tmp_path / "voiceplane.toml"
    deploy_toml.write_text(
        'agent_name = "cli-live-bot"\n'
        'image = "voiceplane/runner-base:dev"\n'
        "\n[scaling]\n"
        "min_agents = 0\n"
        "max_agents = 3\n",
        encoding="utf-8",
    )
    deployed = _invoke_json(
        [
            "deploy",
            "-f",
            str(deploy_toml),
            "--bot-file",
            str(bot_py),
            "--secrets",
            "cli-ai-keys",
            "--note",
            "initial live CLI deploy",
        ],
        env=base_env,
    )
    assert deployed["name"] == "cli-live-bot"
    assert deployed["spec"]["secretRefs"] == ["cli-ai-keys"]
    assert deployed["spec"]["scaling"]["minAgents"] == 0
    assert deployed["spec"]["scaling"]["maxAgents"] == 3

    agents = _invoke_json(["agent", "list"], env=base_env)
    assert [a["name"] for a in agents] == ["cli-live-bot"]

    status = _invoke_json(["agent", "status", "cli-live-bot"], env=base_env)
    assert status["name"] == "cli-live-bot"
    assert status["revision"] == deployed["revision"]

    scaled = _invoke_json(
        ["agent", "scale", "cli-live-bot", "--min-agents", "1", "--max-agents", "6"],
        env=base_env,
    )
    assert scaled["spec"]["scaling"]["minAgents"] == 1
    assert scaled["spec"]["scaling"]["maxAgents"] == 6

    revisions = _invoke_json(["agent", "revisions", "cli-live-bot"], env=base_env)
    assert len(revisions) >= 1

    # 5. API keys CRUD + verifying a minted private API key over live HTTP
    created_key = _invoke_json(
        [
            "keys",
            "create",
            "cli-e2e-priv",
            "--type",
            "private",
            "--role",
            "operator",
        ],
        env=base_env,
    )
    assert created_key["name"] == "cli-e2e-priv"
    assert created_key["keyType"] == "private"
    raw_priv_key = created_key["key"]
    key_id = created_key["id"]

    listed_keys = _invoke_json(["keys", "list"], env=base_env)
    assert any(k["id"] == key_id and not k["isRevoked"] for k in listed_keys)

    # Verify `auth use-key --stdin --verify` against a second isolated config file
    alt_cfg = tmp_path / "alt-config.toml"
    alt_env = {**base_env, "VOICEPLANE_CONFIG": str(alt_cfg)}
    saved_key = _invoke_json(
        ["--gateway-url", base_url, "auth", "use-key", "--stdin", "--verify"],
        env=alt_env,
        input_text=f"{raw_priv_key}\n",
    )
    assert saved_key["me"]["authenticated"] is True
    assert saved_key["me"]["user"]["authType"] == "api_key"
    assert saved_key["me"]["user"]["role"] == "operator"

    revoked = _invoke_json(["keys", "revoke", key_id], env=base_env)
    assert revoked["isRevoked"] is True

    # Revoked private key must now fail /auth/me over live HTTP
    _invoke_json(["auth", "whoami"], env=alt_env, expect_exit=1)

    # 6. Sessions list & agent/secret cleanup
    sessions = _invoke_json(["sessions", "list"], env=base_env)
    assert sessions == []

    deleted_agent = _invoke_json(["agent", "delete", "cli-live-bot"], env=base_env)
    assert deleted_agent["deleted"] is True
    assert _invoke_json(["agent", "list"], env=base_env) == []

    deleted_secret = _invoke_json(["secrets", "delete", "cli-ai-keys"], env=base_env)
    assert deleted_secret["deleted"] is True

    # 7. Logout revokes JWT server-side AND clears local token
    saved_token_before_logout = [
        line.split("=", 1)[1].strip().strip('"')
        for line in cfg_path.read_text(encoding="utf-8").splitlines()
        if line.startswith("token =")
    ][0]
    _invoke_json(["auth", "logout"], env=base_env)

    # Local config no longer has a token -> whoami fails with 401
    _invoke_json(["auth", "whoami"], env=base_env, expect_exit=1)

    # Even re-supplying the old JWT via VOICEPLANE_TOKEN fails because /auth/logout revoked its jti
    _invoke_json(
        ["--gateway-url", base_url, "auth", "whoami"],
        env={**base_env, "VOICEPLANE_TOKEN": saved_token_before_logout},
        expect_exit=1,
    )
