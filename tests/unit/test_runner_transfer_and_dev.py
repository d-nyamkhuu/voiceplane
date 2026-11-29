"""Tests for runner POST /transfer, RunnerArguments metadata, and dev hot-reload factory."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from voiceplane_common.auth import sign_internal_request
from voiceplane_common.constants import ReusePolicy, TransportType
from voiceplane_common.models import ActivatePodRequest
from voiceplane_runner.dev import create_dev_app_from_env
from voiceplane_runner.server import AgentRunner, create_runner_app


class _FakeSIPTransport:
    def __init__(self) -> None:
        self.refer_calls: list[dict[str, Any]] = []
        self.attended_calls: list[dict[str, Any]] = []

    async def sip_refer(self, params: dict[str, Any]) -> None:
        self.refer_calls.append(params)

    async def sip_attended_transfer(self, params: dict[str, Any]) -> None:
        self.attended_calls.append(params)


def _signed_headers(key: str, path: str, body: bytes) -> dict[str, str]:
    headers = sign_internal_request(key, body, method="POST", path=path)
    headers["Content-Type"] = "application/json"
    return headers


def _sip_req(session_id: str) -> ActivatePodRequest:
    return ActivatePodRequest(
        sessionId=session_id,
        agentName="sip-bot",
        transport=TransportType.SIP,
        sipDomain="pbx.example.com",
        sipUser="agent-1",
        sipPassword="secret",
        sipTransport="tls",
    )


async def test_runner_populates_agent_and_pod_name_and_dispatches_sip_transfer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd_key = "runner-cmd-key-32-chars-minimum!!"
    monkeypatch.setenv("VOICEPLANE_RUNNER_COMMAND_KEY", cmd_key)
    monkeypatch.setenv("POD_NAME", "sip-bot-abc123")

    ready = asyncio.Event()
    release = asyncio.Event()
    seen: dict[str, Any] = {}
    fake_sip = _FakeSIPTransport()

    async def bot(args: Any) -> None:
        seen["agent_name"] = args.agent_name
        seen["pod_name"] = args.pod_name
        args.register_transport(fake_sip)
        ready.set()
        await release.wait()

    runner = AgentRunner(
        bot_fn=bot,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    app = create_runner_app(runner)
    await runner.run_prewarm()
    await runner.activate(_sip_req("sess-sip-1"))
    await asyncio.wait_for(ready.wait(), timeout=3.0)

    assert seen == {"agent_name": "sip-bot", "pod_name": "sip-bot-abc123"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        # Unsigned request must be rejected with 401.
        unsigned = await client.post(
            "/transfer",
            json={"transferTo": "sip:support@pbx.example.com", "mode": "cold"},
        )
        assert unsigned.status_code == 401

        # Cold transfer dispatches to SIPTransport.sip_refer.
        cold_body = json.dumps(
            {"transferTo": "sip:support@pbx.example.com", "mode": "cold"}
        ).encode()
        cold_resp = await client.post(
            "/transfer",
            content=cold_body,
            headers=_signed_headers(cmd_key, "/transfer", cold_body),
        )
        assert cold_resp.status_code == 200
        assert cold_resp.json()["via"] == "sip_transport"
        assert fake_sip.refer_calls == [{"toEndPoint": "sip:support@pbx.example.com"}]

        # Warm transfer dispatches to SIPTransport.sip_attended_transfer.
        warm_body = json.dumps({"transferTo": "+15551234567", "mode": "warm"}).encode()
        warm_resp = await client.post(
            "/transfer",
            content=warm_body,
            headers=_signed_headers(cmd_key, "/transfer", warm_body),
        )
        assert warm_resp.status_code == 200
        assert warm_resp.json()["via"] == "sip_transport"
        assert fake_sip.attended_calls == [{"toEndPoint": "tel:+15551234567"}]

    release.set()
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)


async def test_runner_transfer_prefers_custom_handler_and_returns_501_without_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd_key = "runner-cmd-key-32-chars-minimum!!"
    monkeypatch.setenv("VOICEPLANE_RUNNER_COMMAND_KEY", cmd_key)

    ready = asyncio.Event()
    release = asyncio.Event()
    callback_calls: list[tuple[str, str, dict[str, str]]] = []
    use_handler = False

    async def bot(args: Any) -> None:
        if use_handler:

            async def _on_transfer(to: str, mode: str, headers: dict[str, str]) -> None:
                callback_calls.append((to, mode, headers))

            args.register_transfer_handler(_on_transfer)
        ready.set()
        await release.wait()

    runner = AgentRunner(
        bot_fn=bot,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    app = create_runner_app(runner)
    await runner.run_prewarm()
    transport = httpx.ASGITransport(app=app)

    # Without any transfer handler or SIPTransport -> HTTP 501.
    await runner.activate(_sip_req("sess-no-handler"))
    await asyncio.wait_for(ready.wait(), timeout=3.0)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        body = json.dumps({"transferTo": "sip:help@pbx.example.com", "mode": "cold"}).encode()
        resp = await client.post(
            "/transfer", content=body, headers=_signed_headers(cmd_key, "/transfer", body)
        )
        assert resp.status_code == 501
    release.set()
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)

    # With custom transfer handler registered -> HTTP 200 and callback invoked.
    use_handler = True
    ready.clear()
    release.clear()
    await runner.activate(_sip_req("sess-custom-handler"))
    await asyncio.wait_for(ready.wait(), timeout=3.0)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        body = json.dumps(
            {
                "transferTo": "sip:tier2@pbx.example.com",
                "mode": "warm",
                "headers": {"X-Ticket": "T-42"},
            }
        ).encode()
        resp = await client.post(
            "/transfer", content=body, headers=_signed_headers(cmd_key, "/transfer", body)
        )
        assert resp.status_code == 200
        assert resp.json()["via"] == "callback"
        assert callback_calls == [("sip:tier2@pbx.example.com", "warm", {"X-Ticket": "T-42"})]
    release.set()
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)


def test_create_dev_app_from_env_loads_bot_and_mounts_dev_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot_file = tmp_path / "reload_bot.py"
    bot_file.write_text("async def bot(args):\n    return None\n", encoding="utf-8")
    monkeypatch.setenv("VOICEPLANE_DEV_SYS_PATH", str(tmp_path))
    monkeypatch.setenv("VOICEPLANE_DEV_BOT_TARGET", "reload_bot:bot")
    monkeypatch.delenv("VOICEPLANE_RUNNER_COMMAND_KEY", raising=False)

    app = create_dev_app_from_env()
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/dev" in paths
    assert "/dev/start" in paths
    assert "/transfer" in paths
