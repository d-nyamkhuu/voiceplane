"""CLI hardening tests (review finding L8): terminal-injection-safe output, secrets kept off
argv, and namespace-scoped API key defaults."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner
from voiceplane_cli import main as cli

runner = CliRunner()


class _Resp:
    def __init__(self, payload: Any = None, lines: list[str] | None = None) -> None:
        self._payload = payload
        self._lines = lines or []

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return self._payload

    def iter_lines(self):  # noqa: ANN201
        yield from self._lines


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    calls: dict[str, Any] = {}

    def fake_post(url: str, **kwargs: Any) -> _Resp:
        calls["url"] = url
        calls["json"] = kwargs.get("json")
        payload = {
            "keyType": "public",
            "name": "k",
            "key": "pk_x",
            "secret": "s",
        }
        return _Resp(payload)

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.delenv("VOICEPLANE_NAMESPACE", raising=False)
    monkeypatch.delenv("VOICEPLANE_URL", raising=False)
    monkeypatch.setenv("VOICEPLANE_CONFIG", str(tmp_path / "config.toml"))
    return calls


def test_sanitize_terminal_text_strips_escapes_and_controls() -> None:
    raw = (
        "a\x1b[31mred\x1b[0m \x1b]0;title\x07b "
        "\x1b]8;;http://evil\x1b\\link\x1b]8;;\x1b\\ \x9b2J\rz"
    )
    assert cli.sanitize_terminal_text(raw) == "ared b link z"
    assert cli.sanitize_terminal_text("tab\tkept") == "tab\tkept"


def test_pod_logs_printed_without_markup_or_escapes(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = ["[bold red]FAKE[/bold red] \x1b[2J\x1b]0;pwned\x07done"]

    @contextmanager
    def fake_stream(*_args: Any, **_kwargs: Any):  # noqa: ANN202
        yield _Resp(lines=lines)

    monkeypatch.setattr(httpx, "stream", fake_stream)
    result = runner.invoke(cli.app, ["agent", "logs", "pod-1"])
    assert result.exit_code == 0, result.output
    assert "[bold red]FAKE[/bold red]" in result.output  # markup shown literally
    assert "\x1b" not in result.output and "\x07" not in result.output


def test_audit_rows_rendered_as_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {
        "timestamp": "t",
        "actorEmail": "[link=http://evil]x[/link]\x1b]8;;http://evil\x07",
        "action": "a",
        "resourceType": "r",
        "resourceId": None,
        "outcome": "ok",
    }
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _Resp([row]))
    result = runner.invoke(cli.app, ["audit", "list"])
    assert result.exit_code == 0, result.output
    assert "\x1b" not in result.output and "\x07" not in result.output
    # Markup in server data is shown literally instead of becoming a hyperlink.
    assert "[link=" in result.output


def test_secrets_set_reads_value_from_stdin_not_argv(captured: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["secrets", "set", "s1", "OPENAI_API_KEY"], input="sk-123\n")
    assert result.exit_code == 0, result.output
    assert captured["json"] == {"name": "s1", "data": {"OPENAI_API_KEY": "sk-123"}}
    assert "sk-123" not in result.output


def test_secrets_set_from_file(captured: dict[str, Any], tmp_path: Path) -> None:
    f = tmp_path / "key.txt"
    f.write_text("from-file-value\n", encoding="utf-8")
    result = runner.invoke(cli.app, ["secrets", "set", "s1", "--from-file", f"A={f}"])
    assert result.exit_code == 0, result.output
    assert captured["json"]["data"] == {"A": "from-file-value"}


def test_secrets_set_rejects_key_value_on_argv(captured: dict[str, Any]) -> None:
    result = runner.invoke(cli.app, ["secrets", "set", "s1", "B=legacy"], input="x\n")
    assert result.exit_code != 0
    assert captured == {}
    assert "legacy" not in result.output


def test_image_pull_secret_rejects_password_on_argv(captured: dict[str, Any]) -> None:
    result = runner.invoke(
        cli.app,
        ["secrets", "image-pull-secret", "reg", "--server", "ghcr.io", "--username", "u",
         "--password", "hunter2"],
    )  # fmt: skip
    assert result.exit_code != 0
    assert captured == {}


def test_gateway_url_is_a_global_option(
    captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = runner.invoke(cli.app, ["--gateway-url", "https://gw.example/", "keys", "create", "k"])
    assert result.exit_code == 0, result.output
    assert captured["url"] == "https://gw.example/v1/api-keys"

    monkeypatch.setenv("VOICEPLANE_URL", "https://env.example")
    runner.invoke(cli.app, ["keys", "create", "k"])
    assert captured["url"] == "https://env.example/v1/api-keys"


def test_image_pull_secret_password_from_stdin(captured: dict[str, Any]) -> None:
    result = runner.invoke(
        cli.app,
        ["secrets", "image-pull-secret", "reg", "--server", "ghcr.io", "--username", "u",
         "--password-stdin"],
        input="hunter2\n",
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert captured["json"]["password"] == "hunter2"


def test_keys_create_defaults_to_current_namespace(
    captured: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    result = runner.invoke(cli.app, ["keys", "create", "k"])
    assert result.exit_code == 0, result.output
    assert captured["json"]["allowedNamespaces"] == ["voiceplane-agents"]

    monkeypatch.setenv("VOICEPLANE_NAMESPACE", "acme")
    runner.invoke(cli.app, ["keys", "create", "k"])
    assert captured["json"]["allowedNamespaces"] == ["acme"]

    runner.invoke(cli.app, ["keys", "create", "k", "--namespaces", "*"])
    assert captured["json"]["allowedNamespaces"] == ["*"]
