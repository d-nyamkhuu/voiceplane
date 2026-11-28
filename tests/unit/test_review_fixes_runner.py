"""Regression tests for the 2026-11-27 runner review fixes (POD-3, POD-10, POD-11, RUN-1)."""

from __future__ import annotations

import asyncio
import json
import math
import struct
from collections import Counter
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pipecat.frames.frames import (
    EndFrame,
    InputAudioRawFrame,
    SpeechOutputAudioRawFrame,
    TTSAudioRawFrame,
    UserAudioRawFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import TransportParams
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.models import ActivatePodRequest
from voiceplane_runner.server import AgentRunner
from voiceplane_runner.timeline import SessionTimelineCollector, SessionTimelineObserver


def _pcm16(duration_ms: int = 100, sample_rate: int = 16000) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    return b"".join(
        struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / sample_rate)))
        for i in range(n)
    )


def _livekit_req(session_id: str, **extra: Any) -> ActivatePodRequest:
    return ActivatePodRequest(
        sessionId=session_id,
        agentName="review-bot",
        transport=TransportType.LIVEKIT,
        livekitUrl="ws://localhost:7880",
        livekitToken="tok",
        roomName=f"rm-{session_id}",
        gatewayCallbackUrl=f"http://gw/internal/sessions/{session_id}/complete",
        callbackToken="cb-tok",
        **extra,
    )


class _FakeGateway:
    """Stands in for post_signed_callback; can hold one callback kind until released."""

    def __init__(self, block_on: str | None = None) -> None:
        self.block_on = block_on
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.completions: list[dict[str, Any]] = []
        self.recordings: list[bytes] = []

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
        elif url.endswith("/recording"):
            self.recordings.append(raw_body)
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch):
    def install(block_on: str | None = None) -> _FakeGateway:
        fake = _FakeGateway(block_on)
        monkeypatch.setattr("voiceplane_runner.server.post_signed_callback", fake)
        monkeypatch.setattr("voiceplane_runner.timeline.post_signed_callback", fake)
        return fake

    return install


async def _record_user_audio_bot(args: Any) -> None:
    obs = SessionTimelineObserver(args.timeline)
    frame = InputAudioRawFrame(audio=_pcm16(), sample_rate=16000, num_channels=1)
    await obs.on_push_frame(SimpleNamespace(frame=frame, source="in", first_push=True))


# --- POD-3 -------------------------------------------------------------------------------


async def test_cancel_during_cleanup_still_resets_state_and_sets_done(gateway) -> None:
    """A cancel landing in the slow post-session I/O no longer skips the reset (POD-3)."""
    gw = gateway(block_on="/recording")
    runner = AgentRunner(
        bot_fn=_record_user_audio_bot,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    await runner.run_prewarm()
    await runner.activate(_livekit_req("cancel-cleanup", recordAudio=True))
    task = runner._active_task
    assert task is not None
    await asyncio.wait_for(gw.entered.wait(), timeout=3.0)

    # /stop's cancel and a drain's cancel can both land while the recording is uploading.
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0.05)
    gw.release.set()

    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)
    assert runner.state == PodState.WARM
    assert runner._active_request is None and runner._active_task is None
    # The cleanup ran to the end despite the cancellation: recording and callback delivered.
    assert len(gw.recordings) == 1
    assert [c["status"] for c in gw.completions] == ["completed"]

    # The Cooldown pod is claimable again instead of answering 409 forever.
    result = await runner.activate(_livekit_req("cancel-cleanup-2"))
    assert result["accepted"] is True
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)


async def test_stop_does_not_cancel_session_that_is_reporting_completion(
    gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/stop waits for the bot to exit, not for the whole cleanup, before cancelling (POD-3)."""
    monkeypatch.setattr("voiceplane_runner.server._STOP_GRACE_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(
        "voiceplane_runner.server._STOP_CLEANUP_WAIT_SECONDS", 0.05, raising=False
    )
    gw = gateway(block_on="/complete")

    async def bot(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(
        bot_fn=bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()
    await runner.activate(_livekit_req("stop-in-cleanup"))
    await asyncio.sleep(0.05)

    loop = asyncio.get_running_loop()
    started = loop.time()
    stop = asyncio.create_task(runner.stop_active_session())
    await asyncio.wait_for(gw.entered.wait(), timeout=3.0)
    # Hold the completion callback until /stop has returned. Before the fix /stop cancelled the
    # session task after its grace period, mid-callback, so the callback and reset were lost.
    assert (await asyncio.wait_for(stop, timeout=10.0))["stopped"] is True
    stop_secs = loop.time() - started
    gw.release.set()

    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)
    assert [c["status"] for c in gw.completions] == ["cancelled"]
    assert runner.state == PodState.WARM
    assert stop_secs < 2.0
    assert (await runner.activate(_livekit_req("stop-in-cleanup-2")))["accepted"] is True
    await runner.stop_active_session()


async def test_long_exit_reason_no_longer_breaks_completion(gateway) -> None:
    """A bot dying with a >1024-char error still reports and frees the pod (POD-3)."""
    gw = gateway()

    async def bot(args: Any) -> None:
        raise RuntimeError("boom " + "x" * 5000)

    runner = AgentRunner(
        bot_fn=bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()
    await runner.activate(_livekit_req("long-reason"))
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)

    assert len(gw.completions) == 1
    completion = gw.completions[0]
    assert completion["status"] == "error"
    assert completion["exitReason"].startswith("RuntimeError: boom xxx")
    assert len(completion["exitReason"]) <= 1024
    assert runner.state == PodState.WARM


async def test_session_cancelled_before_it_starts_still_releases_pod(gateway) -> None:
    gw = gateway()

    async def bot(args: Any) -> None:  # pragma: no cover - never runs
        raise AssertionError("bot must not start")

    runner = AgentRunner(
        bot_fn=bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()
    await runner.activate(_livekit_req("cancel-before-start"))
    assert runner._active_task is not None
    runner._active_task.cancel()  # before the task's first step

    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)
    assert runner.state == PodState.WARM
    assert [c["status"] for c in gw.completions] == ["cancelled"]


async def test_pod_is_released_before_completion_callback(gateway) -> None:
    """POD-10: the gateway re-registers a Cooldown pod on completion; it must already be WARM."""
    gw = gateway(block_on="/complete")
    runner = AgentRunner(
        bot_fn=_record_user_audio_bot,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    await runner.run_prewarm()
    await runner.activate(_livekit_req("release-first"))
    await asyncio.wait_for(gw.entered.wait(), timeout=3.0)

    assert runner.state == PodState.WARM
    # ...but shutdown still waits for the callback in flight.
    drain = asyncio.create_task(runner.begin_drain())
    await asyncio.sleep(0.1)
    assert not drain.done()
    gw.release.set()
    await asyncio.wait_for(drain, timeout=3.0)
    assert len(gw.completions) == 1
    assert runner.state == PodState.TERMINATED


async def test_stale_smallwebrtc_connection_does_not_start_bot_for_new_session() -> None:
    """POD-11: a late _on_connection from session A must not start A's bot during B."""
    started: list[str] = []

    async def bot(args: Any) -> None:
        started.append(args.session_id)

    runner = AgentRunner(
        bot_fn=bot, reuse_policy=ReusePolicy.COOLDOWN, auto_exit_on_complete=False
    )
    await runner.run_prewarm()

    captured: dict[str, Any] = {}

    class _Handler:
        def __init__(self, **_: Any) -> None:
            pass

        async def handle_web_request(self, request: Any, cb: Any) -> dict[str, Any]:
            captured["cb"] = cb
            return {"sdp": "v=0", "type": "answer", "pc_id": "pc-a"}

        async def close(self) -> None:
            pass

    import pipecat.transports.smallwebrtc.request_handler as rh

    orig = rh.SmallWebRTCRequestHandler
    rh.SmallWebRTCRequestHandler = _Handler  # type: ignore[misc]
    try:
        req_a = ActivatePodRequest(
            sessionId="webrtc-a", agentName="b", transport=TransportType.SMALLWEBRTC
        )
        await runner.activate(req_a)
        await runner.handle_smallwebrtc_offer({"sdp": "v=0\r\n", "type": "offer"})
        stale_cb = captured["cb"]
        # Session A ends before its connection callback fires; session B claims the pod.
        await runner.stop_active_session()
        assert runner.state == PodState.WARM
        await runner.activate(
            ActivatePodRequest(
                sessionId="webrtc-b", agentName="b", transport=TransportType.SMALLWEBRTC
            )
        )

        disconnected: list[bool] = []

        class _Conn:
            async def disconnect(self) -> None:
                disconnected.append(True)

        await stale_cb(_Conn())
        await asyncio.sleep(0.05)
        assert started == []
        assert runner._active_task is None
        assert not runner._offer_received.is_set()
        assert disconnected == [True]
    finally:
        rh.SmallWebRTCRequestHandler = orig  # type: ignore[misc]
        await runner.stop_active_session()


# --- RUN-1 -------------------------------------------------------------------------------


def _tally_recorder(collector: SessionTimelineCollector) -> Counter[str]:
    recorder = collector.audio_recorder
    assert recorder is not None
    tally: Counter[str] = Counter()
    original = recorder.append_frame

    def counting_append(raw_pcm: bytes, **kwargs: Any) -> int:
        tally[kwargs["track"]] += len(raw_pcm)
        return original(raw_pcm, **kwargs)

    recorder.append_frame = counting_append  # type: ignore[method-assign]
    return tally


async def test_user_audio_raw_frame_is_recorded_on_user_track() -> None:
    """LiveKit/Daily emit UserAudioRawFrame, a subclass of InputAudioRawFrame (RUN-1)."""
    collector = SessionTimelineCollector(session_id="ua", pod_name="p", record_audio=True)
    tally = _tally_recorder(collector)
    obs = SessionTimelineObserver(collector)
    pcm = _pcm16()
    frame = UserAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1, user_id="caller")

    await obs.on_push_frame(SimpleNamespace(frame=frame, source="LiveKitInput", first_push=True))

    assert tally == Counter({"user": len(pcm)})
    assert collector.audio_recorder is not None
    assert collector.audio_recorder.has_audio


async def test_bot_audio_subclasses_recorded_once_from_output_transport() -> None:
    collector = SessionTimelineCollector(session_id="bot", pod_name="p", record_audio=True)
    tally = _tally_recorder(collector)
    obs = SessionTimelineObserver(collector)
    out = BaseOutputTransport(TransportParams())
    pcm = _pcm16()

    # The producer's frames are skipped: the output transport re-chunks and pushes them.
    for frame in (
        TTSAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1),
        SpeechOutputAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1),
    ):
        await obs.on_push_frame(SimpleNamespace(frame=frame, source="TTS", first_push=True))
    assert tally == Counter()

    for frame in (
        TTSAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1),
        SpeechOutputAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1),
    ):
        await obs.on_push_frame(SimpleNamespace(frame=frame, source=out, first_push=True))
    assert tally == Counter({"bot": 2 * len(pcm)})


async def test_real_pipeline_records_tts_audio_exactly_once() -> None:
    """End to end through pipecat's BaseOutputTransport: one TTS frame, recorded once."""

    class _Out(BaseOutputTransport):
        async def write_audio_frame(self, frame: Any) -> bool:
            return True

        async def start(self, frame: Any) -> None:
            await super().start(frame)
            await self.set_transport_ready(frame)

    class _Passthrough(FrameProcessor):
        async def process_frame(self, frame: Any, direction: Any) -> None:
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    collector = SessionTimelineCollector(session_id="e2e", pod_name="p", record_audio=True)
    tally = _tally_recorder(collector)
    out = _Out(TransportParams(audio_out_enabled=True, audio_out_sample_rate=16000))
    task = PipelineTask(
        Pipeline([_Passthrough(), out]),
        params=PipelineParams(audio_out_sample_rate=16000),
        observers=[SessionTimelineObserver(collector)],
    )
    pcm = _pcm16(200)

    async def feed() -> None:
        await asyncio.sleep(0.2)
        await task.queue_frame(TTSAudioRawFrame(audio=pcm, sample_rate=16000, num_channels=1))
        await asyncio.sleep(0.5)
        await task.queue_frame(EndFrame())

    feeder = asyncio.create_task(feed())
    await asyncio.wait_for(PipelineRunner(handle_sigint=False).run(task), timeout=10.0)
    await feeder
    # Before the fix the TTS frame and the transport's re-chunked copies were both recorded.
    # The transport may append end-of-stream silence; the speech itself must appear once.
    assert len(pcm) <= tally["bot"] < 2 * len(pcm)
    assert tally["user"] == 0

