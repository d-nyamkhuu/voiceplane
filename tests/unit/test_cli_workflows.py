"""Tests for the upgraded native Voiceplane CLI workflows, config persistence, and output modes."""

from __future__ import annotations

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner
from voiceplane_cli import main as cli
from voiceplane_cli.config import CLIConfig, load_cli_config, save_cli_config

runner = CliRunner()


class _FakeResp:
    def __init__(
        self,
        payload: Any = None,
        *,
        status_code: int = 200,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        lines: list[str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.cookies = cookies or {}
        self.headers = headers or {}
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


@pytest.fixture(autouse=True)
def isolated_cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    cfg_path = tmp_path / "voiceplane" / "config.toml"
    monkeypatch.setenv("VOICEPLANE_CONFIG", str(cfg_path))
    for var in (
        "VOICEPLANE_URL",
        "VOICEPLANE_NAMESPACE",
        "VOICEPLANE_PRIVATE_API_KEY",
        "VOICEPLANE_PUBLIC_API_KEY",
        "VOICEPLANE_OUTPUT",
    ):
        monkeypatch.delenv(var, raising=False)
    return cfg_path


def test_cli_config_persistence_and_0600_permissions(isolated_cli_env: Path) -> None:
    saved = save_cli_config(
        CLIConfig(
            gateway_url="https://vp.example.com",
            token="sk_secret_token",
            public_api_key="pk_pub_key",
            namespace="team-sales",
        )
    )
    assert saved == isolated_cli_env
    mode = stat.S_IMODE(os.stat(saved).st_mode)
    assert mode == 0o600

    loaded = load_cli_config()
    assert loaded.gateway_url == "https://vp.example.com"
    assert loaded.token == "sk_secret_token"
    assert loaded.public_api_key == "pk_pub_key"
    assert loaded.namespace == "team-sales"


def test_auth_login_whoami_use_key_and_logout(
    monkeypatch: pytest.MonkeyPatch, isolated_cli_env: Path
) -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        seen.append(("POST", url, kwargs))
        if url.endswith("/auth/login"):
            return _FakeResp(
                {"user": {"email": "admin@voiceplane.local", "role": "system_admin"}},
                cookies={"__Host-voiceplane_session": "jwt-cookie-token"},
            )
        if url.endswith("/auth/logout"):
            return _FakeResp({"loggedOut": True})
        return _FakeResp({})

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        seen.append(("GET", url, kwargs))
        return _FakeResp(
            {
                "authenticated": True,
                "authMode": "enforced",
                "defaultNamespace": "voiceplane-agents",
                "user": {
                    "id": "u1",
                    "email": "admin@voiceplane.local",
                    "name": "Admin",
                    "role": "system_admin",
                    "authType": "jwt",
                    "allowedNamespaces": ["*"],
                },
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "get", fake_get)

    res = runner.invoke(
        cli.app,
        [
            "--gateway-url",
            "https://gw.voiceplane.io",
            "-o",
            "json",
            "auth",
            "login",
            "--email",
            "admin@voiceplane.local",
            "--password-stdin",
        ],
        input="super-secret-pass\n",
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["gatewayUrl"] == "https://gw.voiceplane.io"
    assert stat.S_IMODE(os.stat(isolated_cli_env).st_mode) == 0o600
    assert load_cli_config().token == "jwt-cookie-token"

    # Subsequent whoami uses persisted gateway URL and token automatically
    res_me = runner.invoke(cli.app, ["-o", "json", "auth", "whoami"])
    assert res_me.exit_code == 0, res_me.output
    me = json.loads(res_me.output)
    assert me["user"]["email"] == "admin@voiceplane.local"
    assert seen[-1][1] == "https://gw.voiceplane.io/auth/me"
    assert seen[-1][2]["headers"]["Authorization"] == "Bearer jwt-cookie-token"

    # auth use-key --public stores public key separately
    res_pub = runner.invoke(
        cli.app, ["-o", "json", "auth", "use-key", "--public", "--stdin"], input="pk_live_123\n"
    )
    assert res_pub.exit_code == 0, res_pub.output
    assert load_cli_config().public_api_key == "pk_live_123"
    assert load_cli_config().token == "jwt-cookie-token"

    # auth logout calls /auth/logout and clears private token
    res_out = runner.invoke(cli.app, ["-o", "json", "auth", "logout"])
    assert res_out.exit_code == 0, res_out.output
    assert json.loads(res_out.output)["loggedOut"] is True
    assert load_cli_config().token is None
    assert load_cli_config().public_api_key == "pk_live_123"


def test_projects_select_persists_active_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_params: dict[str, Any] = {}

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        captured_params.clear()
        captured_params.update(kwargs.get("params") or {})
        return _FakeResp([])

    monkeypatch.setattr(httpx, "get", fake_get)

    r1 = runner.invoke(cli.app, ["-o", "json", "projects", "select", "team-sales"])
    assert r1.exit_code == 0, r1.output
    assert json.loads(r1.output)["namespace"] == "team-sales"

    r2 = runner.invoke(cli.app, ["-o", "json", "agent", "list"])
    assert r2.exit_code == 0, r2.output
    assert captured_params == {"namespace": "team-sales"}

    # Explicit -n overrides selected namespace
    r3 = runner.invoke(cli.app, ["-o", "json", "agent", "list", "-n", "team-hr"])
    assert r3.exit_code == 0, r3.output
    assert captured_params == {"namespace": "team-hr"}


def test_agent_status_revisions_rollback_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("GET", url, kwargs))
        if url.endswith("/v1/agents/bot-1"):
            return _FakeResp(
                {
                    "name": "bot-1",
                    "namespace": "voiceplane-agents",
                    "phase": "Ready",
                    "revision": "rev1234567",
                    "counts": {"pending": 0, "warm": 2, "active": 1, "draining": 0, "total": 3},
                    "spec": {
                        "image": "ghcr.io/acme/bot:v2",
                        "agentProfile": "agent-1x",
                        "scaling": {"minAgents": 2, "maxAgents": 10},
                        "canary": {
                            "revision": "can999",
                            "weight": 20,
                            "image": "ghcr.io/acme/bot:v3",
                        },
                    },
                }
            )
        if url.endswith("/v1/agents/bot-1/revisions"):
            return _FakeResp(
                [
                    {
                        "revisionNumber": 2,
                        "revision": "rev1234567",
                        "isCurrent": True,
                        "isCanary": False,
                        "image": "ghcr.io/acme/bot:v2",
                        "createdBy": "admin@voiceplane.local",
                        "createdAt": "2026-11-24T00:00:00Z",
                        "note": "deploy v2",
                    }
                ]
            )
        if url.endswith("/v1/agents/bot-1/pods"):
            return _FakeResp(
                [
                    {"name": "bot-1-warm", "state": "warm"},
                    {"name": "bot-1-active", "state": "active"},
                ]
            )
        return _FakeResp({})

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("POST", url, kwargs))
        return _FakeResp({"name": "bot-1", "revision": "rev0000001"})

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs: Any):  # noqa: ANN202
        calls.append((method, url, kwargs))
        yield _FakeResp(lines=["line-1", "line-2"])

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "stream", fake_stream)

    r_status = runner.invoke(cli.app, ["-o", "json", "agent", "status", "bot-1"])
    assert r_status.exit_code == 0, r_status.output
    assert json.loads(r_status.output)["phase"] == "Ready"

    r_plain = runner.invoke(cli.app, ["-o", "plain", "agent", "status", "bot-1"])
    assert r_plain.exit_code == 0, r_plain.output
    assert "Canary\tactive (rev=can999, weight=20%" in r_plain.output

    r_revs = runner.invoke(cli.app, ["-o", "json", "agent", "revisions", "bot-1", "--limit", "5"])
    assert r_revs.exit_code == 0, r_revs.output
    assert json.loads(r_revs.output)[0]["revision"] == "rev1234567"

    r_rb = runner.invoke(
        cli.app, ["-o", "json", "agent", "rollback", "bot-1", "--revision", "rev0000001"]
    )
    assert r_rb.exit_code == 0, r_rb.output
    assert json.loads(r_rb.output)["revision"] == "rev0000001"
    assert calls[-1][1].endswith("/v1/agents/bot-1/rollback")

    # --agent picks active pod automatically and passes --tail / --follow (streams NDJSON)
    r_logs = runner.invoke(
        cli.app, ["-o", "json", "agent", "logs", "--agent", "bot-1", "--tail", "50", "--follow"]
    )
    assert r_logs.exit_code == 0, r_logs.output
    ndjson_rows = [json.loads(line) for line in r_logs.output.strip().splitlines()]
    assert ndjson_rows == [
        {"pod": "bot-1-active", "line": "line-1"},
        {"pod": "bot-1-active", "line": "line-2"},
    ]
    assert calls[-1][1].endswith("/v1/pods/bot-1-active/logs")
    assert calls[-1][2]["params"] == {"tail": 50, "follow": "true"}

    # Non-follow -o json emits a single JSON summary object
    r_logs_once = runner.invoke(
        cli.app, ["-o", "json", "agent", "logs", "--agent", "bot-1", "--tail", "50"]
    )
    assert r_logs_once.exit_code == 0, r_logs_once.output
    assert json.loads(r_logs_once.output) == {"pod": "bot-1-active", "lines": ["line-1", "line-2"]}

    # Missing target/pod/agent exits with code 2 (usage error)
    r_bad = runner.invoke(cli.app, ["agent", "logs"])
    assert r_bad.exit_code == 2


def test_deploy_voiceplane_toml_force_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = tmp_path / "voiceplane.toml"
    cfg.write_text(
        'agent_name = "demo"\nimage = "ghcr.io/acme/demo:v1"\nsecret_sets = ["ai"]\n',
        encoding="utf-8",
    )

    r_dry = runner.invoke(
        cli.app, ["-o", "json", "deploy", "-f", str(cfg), "--min-agents", "2", "--dry-run"]
    )
    assert r_dry.exit_code == 0, r_dry.output
    manifest = json.loads(r_dry.output)
    assert manifest["apiVersion"] == "voiceplane.io/v1alpha1"
    assert manifest["kind"] == "VoiceAgent"
    assert manifest["spec"]["scaling"]["minAgents"] == 2

    posted: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        posted["url"] = url
        posted["json"] = kwargs.get("json")
        return _FakeResp(
            {
                "name": "demo",
                "namespace": "voiceplane-agents",
                "revision": "abc1234567",
                "spec": {"scaling": {"minAgents": 2, "maxAgents": 10}},
            }
        )

    monkeypatch.setattr(httpx, "get", lambda *_a, **_k: _FakeResp({}, status_code=404))
    monkeypatch.setattr(httpx, "post", fake_post)
    r_dep = runner.invoke(
        cli.app,
        ["-o", "json", "deploy", "-f", str(cfg), "--min-agents", "2", "--force"],
    )
    assert r_dep.exit_code == 0, r_dep.output
    assert posted["url"].endswith("/v1/agents")
    assert posted["json"]["note"] == "Forced deploy via CLI"


def test_secrets_env_file_unset_delete_and_sessions_get(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("POST", url, kwargs))
        return _FakeResp({"name": "ai-keys", "keys": list(kwargs["json"]["data"].keys())})

    def fake_delete(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("DELETE", url, kwargs))
        return _FakeResp({"deleted": True})

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("GET", url, kwargs))
        if url.endswith("/timeline"):
            return _FakeResp(
                {
                    "session": {
                        "sessionId": "sess-1",
                        "agentName": "bot-1",
                        "namespace": "voiceplane-agents",
                        "status": "completed",
                        "transport": "livekit",
                        "durationMs": 4200,
                    },
                    "summary": {"turnCount": 3},
                    "events": [
                        {
                            "timestamp": "t1",
                            "eventType": "user.transcript",
                            "actor": "user",
                            "title": "User transcript",
                            "text": "hi",
                        }
                    ],
                }
            )
        return _FakeResp(
            {
                "sessionId": "sess-1",
                "agentName": "bot-1",
                "namespace": "voiceplane-agents",
                "transport": "livekit",
                "status": "completed",
                "podName": "bot-1-pod",
                "revision": "rev1",
                "startedAt": "2026-11-24T00:00:00Z",
                "endedAt": "2026-11-24T00:00:04Z",
                "durationMs": 4200,
                "exitReason": "normal",
            }
        )

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "delete", fake_delete)
    monkeypatch.setattr(httpx, "get", fake_get)

    env_file = tmp_path / ".env"
    env_file.write_text("# comment\nOPENAI_API_KEY=sk-1\nexport DEEPGRAM_API_KEY='dg-2'\n")
    r_env = runner.invoke(
        cli.app, ["-o", "json", "secrets", "set", "ai-keys", "--file", str(env_file)]
    )
    assert r_env.exit_code == 0, r_env.output
    assert calls[-1][2]["json"]["data"] == {"OPENAI_API_KEY": "sk-1", "DEEPGRAM_API_KEY": "dg-2"}

    # --file - reads .env lines from stdin
    r_stdin = runner.invoke(
        cli.app, ["-o", "json", "secrets", "set", "ai-keys", "--file", "-"], input="FOO=bar\n"
    )
    assert r_stdin.exit_code == 0, r_stdin.output
    assert calls[-1][2]["json"]["data"] == {"FOO": "bar"}

    r_unset = runner.invoke(cli.app, ["-o", "json", "secrets", "unset", "ai-keys", "FOO"])
    assert r_unset.exit_code == 0, r_unset.output
    assert calls[-1][0] == "DELETE"
    assert calls[-1][1].endswith("/v1/secrets/ai-keys/keys/FOO")

    r_del = runner.invoke(cli.app, ["-o", "json", "secrets", "delete", "ai-keys"])
    assert r_del.exit_code == 0, r_del.output
    assert calls[-1][1].endswith("/v1/secrets/ai-keys")

    r_sess = runner.invoke(cli.app, ["-o", "json", "sessions", "get", "sess-1"])
    assert r_sess.exit_code == 0, r_sess.output
    assert json.loads(r_sess.output)["sessionId"] == "sess-1"

    r_tl = runner.invoke(cli.app, ["-o", "json", "sessions", "get", "sess-1", "--timeline"])
    assert r_tl.exit_code == 0, r_tl.output
    assert json.loads(r_tl.output)["summary"]["turnCount"] == 3

    r_tl_plain = runner.invoke(cli.app, ["-o", "plain", "sessions", "get", "sess-1", "--timeline"])
    assert r_tl_plain.exit_code == 0, r_tl_plain.output
    assert "Turns\t3" in r_tl_plain.output
    assert "user.transcript\tuser\thi" in r_tl_plain.output


def test_api_http_error_exits_with_code_1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_a, **_k: _FakeResp({"detail": "Agent 'missing' not found"}, status_code=404),
    )
    res = runner.invoke(cli.app, ["agent", "status", "missing"])
    assert res.exit_code == 1
    assert "404" in res.output
    assert "Agent 'missing' not found" in res.output


async def test_native_delete_secret_key_endpoint(
    tmp_path: Path, gateway_app, asgi_client, k8s, store
) -> None:
    await store.init_db()
    k8s.secrets[("voiceplane-agents", "ai-keys")] = {"OPENAI_API_KEY": "sk-1", "OTHER": "v2"}
    op_key = await store.create_api_key(
        name="op", key_type="private", role="operator", allowed_namespaces=["voiceplane-agents"]
    )
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="sec-key-del-jwt-secret-32-chars-min",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdr = {"Authorization": f"Bearer {op_key.key}"}
        r_ok = await client.delete("/v1/secrets/ai-keys/keys/OPENAI_API_KEY", headers=hdr)
        assert r_ok.status_code == 200
        assert r_ok.json() == {"deleted": True}
        assert "OPENAI_API_KEY" not in k8s.secrets[("voiceplane-agents", "ai-keys")]
        assert k8s.secrets[("voiceplane-agents", "ai-keys")]["OTHER"] == "v2"

        r_missing = await client.delete("/v1/secrets/ai-keys/keys/OPENAI_API_KEY", headers=hdr)
        assert r_missing.status_code == 404


def test_cli_init_scaffold_dev_and_use_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_cli_env: Path
) -> None:
    project_dir = tmp_path / "my-bot"
    cfg_out = project_dir / "voiceplane.toml"

    r_init = runner.invoke(
        cli.app, ["-o", "json", "init", "--name", "sales-bot", "-f", str(cfg_out)]
    )
    assert r_init.exit_code == 0, r_init.output
    payload = json.loads(r_init.output)
    assert payload["agentName"] == "sales-bot"
    assert (project_dir / "voiceplane.toml").is_file()
    assert (project_dir / "bot.py").is_file()
    assert (project_dir / "Dockerfile").is_file()
    assert (project_dir / ".env.example").is_file()

    # Refuses overwrite without --force
    r_dup = runner.invoke(cli.app, ["init", "--name", "sales-bot", "-f", str(cfg_out)])
    assert r_dup.exit_code == 1

    # auth use-token stores credential securely
    r_tok = runner.invoke(
        cli.app, ["-o", "json", "auth", "use-token", "--stdin"], input="vp_priv_tok_123\n"
    )
    assert r_tok.exit_code == 0, r_tok.output
    assert load_cli_config().token == "vp_priv_tok_123"

    # voiceplane dev resolves bot.py from voiceplane.toml and invokes uvicorn.run
    ran: dict[str, Any] = {}
    import uvicorn

    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda app_obj, **kw: ran.update({"app": app_obj, **kw}),
    )
    r_dev = runner.invoke(
        cli.app,
        ["dev", "-f", str(cfg_out), "--host", "127.0.0.1", "--port", "9099"],
    )
    assert r_dev.exit_code == 0, r_dev.output
    assert ran["host"] == "127.0.0.1" and ran["port"] == 9099


def test_cli_remaining_agent_session_key_webhook_and_analytics_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("GET", url, kwargs))
        if url.endswith("/canary"):
            return _FakeResp(
                {
                    "agentName": "bot-1",
                    "namespace": "voiceplane-agents",
                    "active": True,
                    "stableRevision": "rev1",
                    "canaryRevision": "rev2",
                    "weight": 20,
                    "stableMetrics": {"totalSessions": 10, "errorRate": 0.0},
                    "canaryMetrics": {"totalSessions": 2, "errorRate": 0.0},
                }
            )
        if url.endswith("/v1/sessions/analytics"):
            return _FakeResp({"totalSessions": 12, "p50TtfbMs": 180.0, "p95TtfbMs": 320.0})
        return _FakeResp({})

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("POST", url, kwargs))
        if url.endswith("/restart"):
            return _FakeResp({"name": "bot-1", "revision": "rev-restarted"})
        if url.endswith("/canary/promote"):
            return _FakeResp({"name": "bot-1", "revision": "rev2"})
        if url.endswith("/dialout"):
            return _FakeResp({"sessionId": "s-dial", "status": "dialing"})
        if url.endswith("/transfer"):
            return _FakeResp({"sessionId": "s-1", "transferred": True, "mode": "cold"})
        if url.endswith("/stop"):
            return _FakeResp({"stopped": True})
        if url.endswith("/test"):
            return _FakeResp({"success": True, "statusCode": 200, "error": None})
        return _FakeResp({})

    def fake_patch(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("PATCH", url, kwargs))
        return _FakeResp({"name": "bot-1", "spec": {"scaling": kwargs.get("json")}})

    def fake_put(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("PUT", url, kwargs))
        return _FakeResp({"name": "bot-1", "spec": {"canary": {"revision": "rev2", "weight": 25}}})

    def fake_delete(url: str, **kwargs: Any) -> _FakeResp:
        calls.append(("DELETE", url, kwargs))
        return _FakeResp({"revoked": True})

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(httpx, "patch", fake_patch)
    monkeypatch.setattr(httpx, "put", fake_put)
    monkeypatch.setattr(httpx, "delete", fake_delete)

    assert runner.invoke(cli.app, ["-o", "json", "agent", "restart", "bot-1"]).exit_code == 0
    assert (
        runner.invoke(
            cli.app,
            ["-o", "json", "agent", "scale", "bot-1", "--min-agents", "2", "--max-agents", "8"],
        ).exit_code
        == 0
    )
    assert runner.invoke(cli.app, ["-o", "plain", "agent", "canary", "bot-1"]).exit_code == 0
    assert (
        runner.invoke(
            cli.app, ["-o", "json", "agent", "canary", "bot-1", "--weight", "25", "-r", "rev2"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(cli.app, ["-o", "json", "agent", "canary", "bot-1", "--promote"]).exit_code
        == 0
    )
    assert runner.invoke(cli.app, ["-o", "json", "sessions", "stop", "s-1"]).exit_code == 0
    assert (
        runner.invoke(
            cli.app,
            [
                "-o",
                "json",
                "sessions",
                "dialout",
                "bot-1",
                "--to",
                "+15551234567",
                "--provider",
                "livekit_sip",
                "--trunk-id",
                "ST_1",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.app,
            ["-o", "json", "sessions", "transfer", "s-1", "--to", "tel:+18005551212"],
        ).exit_code
        == 0
    )
    assert runner.invoke(cli.app, ["-o", "json", "keys", "revoke", "key-1"]).exit_code == 0
    assert runner.invoke(cli.app, ["-o", "json", "webhooks", "test", "wh-1"]).exit_code == 0
    r_ana = runner.invoke(cli.app, ["-o", "json", "analytics"])
    assert r_ana.exit_code == 0 and json.loads(r_ana.output)["totalSessions"] == 12

