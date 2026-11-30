"""Runner pre-connect timeout, stop and SIGTERM handling, the session audio recorder, and
timeline deduplication and bounds.
"""

from __future__ import annotations

import asyncio
import json
import math
import signal
import struct
import threading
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
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.models import (
    ActivatePodRequest,
)
from voiceplane_runner import cli as runner_cli
from voiceplane_runner.recording import SessionAudioRecorder
from voiceplane_runner.server import AgentRunner, create_runner_app
from voiceplane_runner.timeline import SessionTimelineCollector, SessionTimelineObserver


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


# --------------------------------------- timeline broadcast-frame deduplication


async def test_broadcast_frames_deduplicated_in_real_pipecat_pipeline() -> None:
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


async def test_broadcast_dedup_handles_upstream_first_and_omitted_direction_mocks() -> None:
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


# ------------------------------------------------- pre-connect timeout and stop


async def test_preconnect_timeout_returns_pod_to_warm_before_callback_and_never_clobbers_session_b(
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

    # The Cooldown pod is ALREADY WARM while Session A's callback is still in flight,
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


async def test_preconnect_stop_survives_handler_cancel_and_begin_drain_waits_for_cleanup(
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

    # Pod is ALREADY WARM and cleanup task is still alive in _cleanup_tasks.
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


# ----------------------------------------------------- second SIGTERM during pre-connect


async def test_runner_second_sigterm_on_preconnect_runs_tracked_cleanup(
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


# ------------------------------------------------------- session audio recorder


def test_session_audio_recorder_thread_safe_append_wav_and_clear() -> None:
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


# ----------------------------------------- bounded tool results in the timeline


async def test_large_tool_result_is_bounded_and_never_drops_tool_completed() -> None:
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
