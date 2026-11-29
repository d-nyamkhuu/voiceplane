"""Regression tests for the 2026-11-28 runner, CLI, and example review fixes.

Covers H-9, H-10, H-11 (CLI), M-13 (runner), M-19, M-20, L-12, L-13, and L-14.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import math
import signal
import struct
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    FunctionCallCancelFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InterruptionFrame,
    StartFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner
from typer.testing import CliRunner
from voiceplane_cli import main as cli
from voiceplane_cli.config import CLIConfig, load_cli_config, save_cli_config
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.models import (
    ActivatePodRequest,
    AgentCanaryRequest,
    AgentUpsertRequest,
)
from voiceplane_runner import cli as runner_cli
from voiceplane_runner.recording import SessionAudioRecorder
from voiceplane_runner.server import AgentRunner, create_runner_app
from voiceplane_runner.timeline import SessionTimelineCollector, SessionTimelineObserver

ROOT = Path(__file__).resolve().parents[2]
cli_runner = CliRunner()


def _pcm16(duration_ms: int = 50, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    return struct.pack(
        f"<{n}h",
        *[int(6000 * math.sin(2 * math.pi * 440.0 * i / sample_rate)) for i in range(n)],
    )


class _FakeGateway:
    def __init__(self, block_on: str | None = None) -> None:
        self.block_on = block_on
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.completions: list[dict[str, Any]] = []

    async def __call__(
        self,
        url: str,
        raw_body: bytes,
        *,
        callback_token: str | None = None,
        callback_key: str | None = None,
        content_type: str = "application/json",
        client: Any = None,
    ) -> httpx.Response:
        if self.block_on and self.block_on in url:
            self.entered.set()
            await self.release.wait()
        if url.endswith("/complete"):
            self.completions.append(json.loads(raw_body))
        return httpx.Response(200, json={"ok": True})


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


# -------------------------------------------------------------------------- H-9


async def test_h9_broadcast_frames_deduplicated_in_real_pipecat_pipeline() -> None:
    """Real Pipecat 1.17 broadcast_frame emits DOWNSTREAM + UPSTREAM siblings with distinct IDs;
    SessionTimelineObserver must record each speaking/interruption/tool event exactly once."""

    class _Broadcaster(FrameProcessor):
        async def process_frame(self, frame: Any, direction: FrameDirection) -> None:
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            if isinstance(frame, StartFrame):
                await self.broadcast_frame(UserStartedSpeakingFrame)
                await asyncio.sleep(0.02)
                await self.broadcast_frame(UserStoppedSpeakingFrame)
                await self.broadcast_frame(
                    FunctionCallInProgressFrame,
                    function_name="lookup_order",
                    tool_call_id="tc-1",
                    arguments={"id": "42"},
                )
                await asyncio.sleep(0.02)
                await self.broadcast_frame(
                    FunctionCallResultFrame,
                    function_name="lookup_order",
                    tool_call_id="tc-1",
                    arguments={"id": "42"},
                    result={"status": "shipped"},
                )
                await self.broadcast_frame(
                    FunctionCallInProgressFrame,
                    function_name="cancel_me",
                    tool_call_id="tc-2",
                    arguments={},
                )
                await self.broadcast_frame(
                    FunctionCallCancelFrame,
                    function_name="cancel_me",
                    tool_call_id="tc-2",
                )
                await self.broadcast_frame(BotStartedSpeakingFrame)
                await asyncio.sleep(0.02)
                await self.broadcast_frame(BotStoppedSpeakingFrame)
                await self.broadcast_frame(InterruptionFrame)

    class _Sink(FrameProcessor):
        async def process_frame(self, frame: Any, direction: FrameDirection) -> None:
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    collector = SessionTimelineCollector(
        session_id="bcast-e2e",
        pod_name="p",
        capture_tool_payloads=True,
    )
    observer = SessionTimelineObserver(collector)
    worker = PipelineWorker(
        Pipeline([_Sink(), _Broadcaster(), _Sink()]),
        params=PipelineParams(),
        observers=[observer],
    )
    await worker.queue_frame(EndFrame())
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await asyncio.wait_for(runner.run(), timeout=10.0)

    evts = collector.recorded_events
    types = [e.eventType for e in evts]
    assert types.count("user.speaking") == 1
    assert types.count("bot.speaking") == 1
    assert types.count("user.interruption") == 1
    assert types.count("tool.started") == 2
    assert types.count("tool.completed") == 1
    assert types.count("tool.cancelled") == 1
    assert observer._turn_index == 1

    user_ev = next(e for e in evts if e.eventType == "user.speaking")
    bot_ev = next(e for e in evts if e.eventType == "bot.speaking")
    assert user_ev.durationMs is not None and user_ev.durationMs >= 10
    assert bot_ev.durationMs is not None and bot_ev.durationMs >= 10


async def test_h9_broadcast_dedup_handles_upstream_first_and_omitted_direction_mocks() -> None:
    collector = SessionTimelineCollector(session_id="bcast-mock", pod_name="p")
    obs = SessionTimelineObserver(collector)

    # Case 1: UPSTREAM arrives BEFORE DOWNSTREAM -> UPSTREAM skipped, DOWNSTREAM recorded once.
    down = InterruptionFrame()
    up = InterruptionFrame()
    down.broadcast_sibling_id = up.id
    up.broadcast_sibling_id = down.id
    await obs.on_push_frame(
        SimpleNamespace(frame=up, source="s", first_push=True, direction=FrameDirection.UPSTREAM)
    )
    await obs.on_push_frame(
        SimpleNamespace(
            frame=down, source="s", first_push=True, direction=FrameDirection.DOWNSTREAM
        )
    )
    assert [e.eventType for e in collector.recorded_events] == ["user.interruption"]

    # Case 2: Synthetic mock omitting direction -> still deduped via broadcast_sibling_id.
    f1 = InterruptionFrame()
    f2 = InterruptionFrame()
    f1.broadcast_sibling_id = f2.id
    f2.broadcast_sibling_id = f1.id
    await obs.on_push_frame(SimpleNamespace(frame=f1, source="s", first_push=True))
    await obs.on_push_frame(SimpleNamespace(frame=f2, source="s", first_push=True))
    assert len(collector.recorded_events) == 2


# ------------------------------------------------------------------------- H-10


async def test_h10_preconnect_timeout_preserves_pod10_and_never_clobbers_session_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session A's pre-connect timeout releases Cooldown pod to WARM before callback, tracks
    cleanup in _cleanup_tasks, and can never clobber Session B's state or _active_session_done."""
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "0.05")
    gw = _FakeGateway(block_on="/complete")
    monkeypatch.setattr("voiceplane_runner.server.post_signed_callback", gw)

    async def noop_bot(_args: Any) -> None:
        return None

    runner = AgentRunner(
        bot_fn=noop_bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()

    req_a = ActivatePodRequest(
        sessionId="sess-a",
        agentName="bot",
        transport=TransportType.WEBSOCKET,
        gatewayCallbackUrl="http://gw/internal/sessions/sess-a/complete",
        callbackToken="tok-a",
    )
    await runner.activate(req_a)
    done_a = runner._active_session_done

    # Wait for Session A's connect timeout to enter _notify_gateway_complete.
    await asyncio.wait_for(gw.entered.wait(), timeout=3.0)

    # POD-10: Cooldown pod is ALREADY WARM while Session A's callback is still in flight,
    # and cleanup is tracked in _cleanup_tasks.
    assert runner.state == PodState.WARM
    assert runner._active_request is None
    assert len(runner._cleanup_tasks) == 1

    # /stop arriving during Session A's callback is a safe no-op.
    await runner.stop_active_session()
    assert runner.state == PodState.WARM

    # Session B claims the WARM pod while Session A's callback is still blocked!
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "60")
    req_b = ActivatePodRequest(
        sessionId="sess-b",
        agentName="bot",
        transport=TransportType.WEBSOCKET,
        gatewayCallbackUrl="http://gw/internal/sessions/sess-b/complete",
        callbackToken="tok-b",
    )
    await runner.activate(req_b)
    done_b = runner._active_session_done
    assert runner.state == PodState.ACTIVE
    assert runner._active_request is req_b

    # Now let Session A's timeout callback finish -> MUST NOT clobber Session B!
    gw.release.set()
    await asyncio.wait_for(done_a.wait(), timeout=3.0)
    await asyncio.sleep(0.02)

    assert runner.state == PodState.ACTIVE
    assert runner._active_request is req_b
    assert not done_b.is_set()
    assert [c["status"] for c in gw.completions] == ["timeout"]

    # Clean up Session B.
    await runner.stop_active_session()
    await asyncio.wait_for(done_b.wait(), timeout=3.0)


async def test_h10_preconnect_stop_survives_handler_cancel_and_begin_drain_waits_for_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling /stop mid-callback must not strand the pod in ACTIVE, and begin_drain must
    await the tracked pre-connect cleanup task."""
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "60")
    gw = _FakeGateway(block_on="/complete")
    monkeypatch.setattr("voiceplane_runner.server.post_signed_callback", gw)

    async def noop_bot(_args: Any) -> None:
        return None

    runner = AgentRunner(
        bot_fn=noop_bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()
    req = ActivatePodRequest(
        sessionId="sess-stop-cancel",
        agentName="bot",
        transport=TransportType.WEBSOCKET,
        gatewayCallbackUrl="http://gw/internal/sessions/sess-stop-cancel/complete",
        callbackToken="tok",
    )
    await runner.activate(req)
    done_ev = runner._active_session_done

    stop_task = asyncio.create_task(runner.stop_active_session(reason="gateway_stop"))
    await asyncio.wait_for(gw.entered.wait(), timeout=3.0)
    # Simulate gateway's 10s HTTP client timeout cancelling the /stop ASGI handler!
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task

    # Pod is ALREADY WARM (POD-10) and cleanup task is still alive in _cleanup_tasks.
    assert runner.state == PodState.WARM
    assert len(runner._cleanup_tasks) == 1

    # begin_drain waits for the in-flight pre-connect completion callback before terminating.
    drain_task = asyncio.create_task(runner.begin_drain())
    await asyncio.sleep(0.05)
    assert not drain_task.done()

    gw.release.set()
    await asyncio.wait_for(drain_task, timeout=3.0)
    assert done_ev.is_set()
    assert runner.state == PodState.TERMINATED
    assert [c["status"] for c in gw.completions] == ["cancelled"]


# ------------------------------------------------------------------------- M-13 (runner)


async def test_m13_runner_second_sigterm_on_preconnect_runs_tracked_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-connect session stopped by SIGTERM timeout / 2nd SIGTERM still exits cleanly."""
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "60")
    gw = _FakeGateway()
    monkeypatch.setattr("voiceplane_runner.server.post_signed_callback", gw)

    async def noop_bot(_args: Any) -> None:
        return None

    runner = AgentRunner(bot_fn=noop_bot, auto_exit_on_complete=False)
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="preconn-sigterm",
            agentName="bot",
            transport=TransportType.WEBSOCKET,
            gatewayCallbackUrl="http://gw/internal/sessions/preconn-sigterm/complete",
            callbackToken="tok",
        )
    )

    captured_server: dict[str, Any] = {}
    loop_handlers: dict[signal.Signals, Any] = {}

    class _FakeServer(runner_cli._DrainAwareUvicornServer):
        def __init__(self, config: Any) -> None:
            super().__init__(config=config)
            captured_server["server"] = self
            self.serve_started = asyncio.Event()

        async def serve(self, sockets: Any = None) -> None:
            self.serve_started.set()
            while not self.should_exit:
                await asyncio.sleep(0.01)
            await runner.begin_drain()

    loop = asyncio.get_running_loop()
    orig_add, orig_remove = loop.add_signal_handler, loop.remove_signal_handler
    monkeypatch.setattr(runner_cli, "_DrainAwareUvicornServer", _FakeServer)
    monkeypatch.setattr(
        loop,
        "add_signal_handler",
        lambda sig, cb, *a: loop_handlers.__setitem__(sig, lambda: cb(*a)),
    )
    monkeypatch.setattr(
        loop,
        "remove_signal_handler",
        lambda sig: loop_handlers.pop(sig, None) is not None,
    )

    try:
        app = create_runner_app(runner)
        serve_task = asyncio.create_task(
            runner_cli.serve_runner(
                app, runner, host="127.0.0.1", port=18082, drain_grace_seconds=0.05
            )
        )
        await asyncio.sleep(0.02)
        await asyncio.wait_for(captured_server["server"].serve_started.wait(), timeout=2.0)
        loop_handlers[signal.SIGTERM]()
        await asyncio.wait_for(serve_task, timeout=3.0)
        assert runner.state == PodState.TERMINATED
        assert runner._active_session_done.is_set()
        assert len(gw.completions) == 1
    finally:
        monkeypatch.setattr(loop, "add_signal_handler", orig_add)
        monkeypatch.setattr(loop, "remove_signal_handler", orig_remove)


# ------------------------------------------------------------------------- M-19


def test_m19_session_audio_recorder_thread_safe_append_wav_and_clear() -> None:
    recorder = SessionAudioRecorder(sample_rate=16000)
    errors: list[BaseException] = []
    pcm_16k = _pcm16(20, 16000)
    pcm_24k = _pcm16(20, 24000)

    def writer_user() -> None:
        try:
            for i in range(60):
                recorder.append_frame(
                    pcm_16k, sample_rate=16000, num_channels=1, track="user", offset_ms=i * 20
                )
        except BaseException as exc:
            errors.append(exc)

    def writer_bot() -> None:
        try:
            for i in range(60):
                recorder.append_frame(
                    pcm_24k, sample_rate=24000, num_channels=1, track="bot", offset_ms=i * 20
                )
        except BaseException as exc:
            errors.append(exc)

    def reader_and_clearer() -> None:
        try:
            for i in range(40):
                wav = recorder.to_wav_bytes()
                assert wav[:4] == b"RIFF"
                if i == 20:
                    recorder.clear()
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=writer_user),
        threading.Thread(target=writer_bot),
        threading.Thread(target=reader_and_clearer),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert errors == []
    recorder.clear()
    assert recorder.size_bytes == 0
    assert not recorder.has_audio


# ------------------------------------------------------------------------- L-12


async def test_l12_large_tool_result_is_bounded_and_never_drops_tool_completed() -> None:
    collector = SessionTimelineCollector(
        session_id="big-tool", pod_name="p", capture_tool_payloads=True
    )
    obs = SessionTimelineObserver(collector)

    huge_result = {f"key_{i}": "x" * 1800 for i in range(30)}  # > 54 KB serialized
    assert len(json.dumps(huge_result)) > 16384

    await obs.on_push_frame(
        SimpleNamespace(
            frame=FunctionCallInProgressFrame(
                function_name="fetch_docs", tool_call_id="tc-big", arguments={"q": "y" * 1500}
            ),
            source="llm",
            first_push=True,
            direction=FrameDirection.DOWNSTREAM,
        )
    )
    await obs.on_push_frame(
        SimpleNamespace(
            frame=FunctionCallResultFrame(
                function_name="fetch_docs",
                tool_call_id="tc-big",
                arguments={"q": "y" * 1500},
                result=huge_result,
            ),
            source="llm",
            first_push=True,
            direction=FrameDirection.DOWNSTREAM,
        )
    )

    evts = collector.recorded_events
    assert [e.eventType for e in evts] == ["tool.started", "tool.completed"]
    completed = evts[1]
    assert completed.payload["toolName"] == "fetch_docs"
    assert completed.payload["toolCallId"] == "tc-big"
    assert completed.payload.get("_truncated") is True
    assert len(json.dumps(completed.payload, default=str)) <= 16384

    # Defensive fallback if a caller ever passes an invalid category/actor directly to record().
    fallback = collector.record(
        category="not_a_category",
        event_type="custom.event",
        title="Fallback test",
        actor="not_an_actor",
        payload={"a": 1},
    )
    assert fallback.eventType == "custom.event"
    assert fallback.payload == {"_truncated": True}


# ------------------------------------------------------------------------- H-11 (CLI)


def test_h11_cli_imageless_bot_file_deploy_and_canary_validate_against_gateway_models(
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


# ------------------------------------------------------------------------- M-20


def test_m20_insecure_http_warnings_on_login_and_direct_httpx_calls(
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


def test_m20_save_credential_verify_checks_candidate_before_saving(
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


# ------------------------------------------------------------------------- L-13


def test_l13_cli_secret_input_edge_cases(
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


# ------------------------------------------------------------------------- L-14


async def test_l14_example_bot_safe_hold_seconds_everywhere() -> None:
    bot_path = ROOT / "examples" / "livekit-agent" / "bot.py"
    spec = importlib.util.spec_from_file_location("example_livekit_bot_l14", bot_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Verify _safe_hold_seconds handles invalid, None, non-finite, and out-of-range inputs.
    assert mod._safe_hold_seconds({"holdSeconds": None}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "not-a-number"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "nan"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": "inf"}, 60) == 60.0
    assert mod._safe_hold_seconds({"holdSeconds": -10}, 60) == 1.0
    assert mod._safe_hold_seconds({"holdSeconds": 999999}, 60) == 14400.0
    assert mod._safe_hold_seconds({"holdSeconds": "42.5"}, 60) == 42.5

    # Verify AST has no raw float(...get("holdSeconds"...)) calls outside _safe_hold_seconds.
    tree = ast.parse(bot_path.read_text(encoding="utf-8"))
    raw_casts: list[str] = []

    class _FloatHoldVisitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node.name == "_safe_hold_seconds":
                return
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id == "float":
                src = ast.unparse(node)
                if "holdSeconds" in src:
                    raw_casts.append(src)
            self.generic_visit(node)

    _FloatHoldVisitor().visit(tree)
    assert raw_casts == [], f"Raw float() casts on holdSeconds found: {raw_casts}"

    # Verify _run_livekit_rtc_agent handles invalid holdSeconds when rtc is absent.
    from voiceplane_runner.types import LiveKitRunnerArguments

    mod._PREWARMED_MODELS.pop("livekit_rtc", None)
    cancel = asyncio.Event()
    cancel.set()
    args = LiveKitRunnerArguments(
        session_id="s-l14",
        body={"holdSeconds": "bad"},
        idle_timeout_seconds=10,
        cancel_event=cancel,
        url="ws://localhost:7880",
        token="tok",
        room_name="rm",
    )
    await asyncio.wait_for(mod._run_livekit_rtc_agent(args), timeout=2.0)
