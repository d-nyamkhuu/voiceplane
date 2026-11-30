"""Unit tests for runner SIGTERM drain, autoRecord retries, DTMF, and operator leader election."""

from __future__ import annotations

import asyncio
import math
import signal
import struct
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from pipecat.frames.frames import (
    InputAudioRawFrame,
    InputDTMFFrame,
    KeypadEntry,
    OutputAudioRawFrame,
    OutputDTMFFrame,
)
from voiceplane_common.constants import PodState, TransportType
from voiceplane_common.models import ActivatePodRequest
from voiceplane_operator.leader import LeaseLeaderElector
from voiceplane_runner import cli as runner_cli
from voiceplane_runner.server import AgentRunner, create_runner_app
from voiceplane_runner.timeline import SessionTimelineCollector, SessionTimelineObserver


def _pcm16(sample_rate: int = 16000, duration_ms: int = 100) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    return struct.pack(
        f"<{n}h", *[int(5000 * math.sin(2 * math.pi * 440.0 * i / sample_rate)) for i in range(n)]
    )


async def test_serve_runner_sigterm_drains_active_call_before_setting_should_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First SIGTERM during an active call defers should_exit until the call finishes."""
    started = asyncio.Event()
    release_call = asyncio.Event()

    async def active_bot(_args: Any) -> None:
        started.set()
        await release_call.wait()

    runner = AgentRunner(bot_fn=active_bot, auto_exit_on_complete=False)
    monkeypatch.setattr(runner, "_notify_gateway_complete", lambda *_a, **_k: asyncio.sleep(0))
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="drain-sess-1",
            agentName="drain-bot",
            transport=TransportType.LIVEKIT,
            livekitUrl="ws://localhost:7880",
            livekitToken="tok",
            roomName="rm-drain",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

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

    loop = asyncio.get_running_loop()
    orig_add = loop.add_signal_handler
    orig_remove = loop.remove_signal_handler

    def fake_add(sig: signal.Signals, cb: Any, *args: Any) -> None:
        loop_handlers[sig] = lambda: cb(*args)

    def fake_remove(sig: signal.Signals) -> bool:
        loop_handlers.pop(sig, None)
        return True

    monkeypatch.setattr(runner_cli, "_DrainAwareUvicornServer", _FakeServer)
    monkeypatch.setattr(loop, "add_signal_handler", fake_add)
    monkeypatch.setattr(loop, "remove_signal_handler", fake_remove)

    try:
        app = create_runner_app(runner)
        serve_task = asyncio.create_task(
            runner_cli.serve_runner(
                app, runner, host="127.0.0.1", port=18080, drain_grace_seconds=5
            )
        )
        await asyncio.sleep(0.05)
        server = captured_server["server"]
        await asyncio.wait_for(server.serve_started.wait(), timeout=2.0)

        # First SIGTERM during active call -> draining=True, state=DRAINING, should_exit stays False
        loop_handlers[signal.SIGTERM]()
        await asyncio.sleep(0.05)
        assert runner.draining is True
        assert runner.state == PodState.DRAINING
        assert server.should_exit is False

        # Finish active call -> drain task releases and sets should_exit=True
        release_call.set()
        await asyncio.wait_for(serve_task, timeout=3.0)
        assert server.should_exit is True
    finally:
        monkeypatch.setattr(loop, "add_signal_handler", orig_add)
        monkeypatch.setattr(loop, "remove_signal_handler", orig_remove)


async def test_runner_auto_record_uploads_wav_with_retry_on_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner captures PCM frames via SessionTimelineObserver and retries WAV upload on 503."""
    uploads: list[tuple[str, bytes, str]] = []

    async def fake_post_signed(
        url: str,
        raw_body: bytes,
        *,
        callback_token: str | None = None,
        callback_key: str | None = None,
        content_type: str = "application/json",
    ) -> httpx.Response:
        if "/recording" in url:
            uploads.append((url, raw_body, content_type))
            if len(uploads) == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"stored": True})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr("voiceplane_runner.server.post_signed_callback", fake_post_signed)
    monkeypatch.setattr("voiceplane_runner.timeline.post_signed_callback", fake_post_signed)
    monkeypatch.setattr("voiceplane_runner.server._RECORDING_RETRY_BACKOFFS", (0.01, 0.01))

    async def rec_bot(args: Any) -> None:
        assert args.timeline is not None
        obs = SessionTimelineObserver(args.timeline)

        # Timeline frames are matched with isinstance against the real pipecat classes.
        await obs.on_push_frame(
            SimpleNamespace(
                frame=InputAudioRawFrame(
                    audio=_pcm16(16000, 100), sample_rate=16000, num_channels=1
                ),
                source="in",
                first_push=True,
            )
        )
        await obs.on_push_frame(
            SimpleNamespace(
                frame=OutputAudioRawFrame(
                    audio=_pcm16(16000, 100), sample_rate=16000, num_channels=1
                ),
                source="out",
                first_push=True,
            )
        )

    runner = AgentRunner(bot_fn=rec_bot, auto_exit_on_complete=False)
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="auto-rec-sess",
            agentName="rec-bot",
            transport=TransportType.LIVEKIT,
            livekitUrl="ws://localhost:7880",
            livekitToken="tok",
            roomName="rm-rec",
            gatewayCallbackUrl="http://gw/internal/sessions/auto-rec-sess/complete",
            callbackToken="cb-tok",
            recordAudio=True,
        )
    )
    await asyncio.wait_for(runner._active_session_done.wait(), timeout=3.0)

    assert len(uploads) == 2
    assert uploads[0][0].endswith("/internal/sessions/auto-rec-sess/recording")
    assert uploads[0][2] == "audio/wav"
    assert uploads[0][1][:4] == b"RIFF"


async def test_timeline_observer_captures_input_and_output_dtmf_frames() -> None:
    collector = SessionTimelineCollector(session_id="dtmf-obs-1", pod_name="dtmf-pod-1")
    obs = SessionTimelineObserver(collector)

    # Timeline frames are matched with isinstance against the real pipecat classes.
    in_dtmf = InputDTMFFrame(button=KeypadEntry.SEVEN)
    out_dtmf = OutputDTMFFrame(buttons=[KeypadEntry.NINE, KeypadEntry.POUND])

    await obs.on_push_frame(SimpleNamespace(frame=in_dtmf, source="in", first_push=True))
    await obs.on_push_frame(SimpleNamespace(frame=out_dtmf, source="out", first_push=True))

    evts = collector.recorded_events
    assert [(e.eventType, e.actor, e.payload["digit"]) for e in evts] == [
        ("user.dtmf", "user", "7"),
        ("bot.dtmf", "bot", "9"),
        ("bot.dtmf", "bot", "#"),
    ]


class _FakeCoordApi:
    def __init__(self) -> None:
        self.lease: Any = None
        self.conflict_next: bool = False

    async def read_namespaced_lease(self, name: str, namespace: str) -> Any:
        if self.lease is None:
            raise ApiException(status=404)
        return self.lease

    async def create_namespaced_lease(self, namespace: str, body: Any) -> Any:
        if self.conflict_next:
            self.conflict_next = False
            raise ApiException(status=409)
        self.lease = body
        return body

    async def replace_namespaced_lease(self, name: str, namespace: str, body: Any) -> Any:
        if self.conflict_next:
            self.conflict_next = False
            raise ApiException(status=409)
        self.lease = body
        return body


async def test_operator_lease_leader_election_acquire_renew_failover_and_conflict() -> None:
    api = _FakeCoordApi()
    op1 = LeaseLeaderElector(identity="op-1", lease_duration_seconds=10)
    op2 = LeaseLeaderElector(identity="op-2", lease_duration_seconds=10)
    op1._coord_api = api
    op2._coord_api = api

    # op1 creates Lease on 404 and becomes leader
    assert await op1.try_acquire_or_renew() is True
    assert op1.is_leader is True

    # op2 sees active lease held by op1 and stays standby
    assert await op2.try_acquire_or_renew() is False
    assert op2.is_leader is False

    # op1 renews successfully
    assert await op1.try_acquire_or_renew() is True
    assert op1.is_leader is True

    # A back-dated renew_time alone (e.g. a skewed clock) no longer expires the lease:
    # op2 judges expiry only by its own monotonic clock since it last saw the lease change.
    api.lease.spec.renew_time = datetime.now(UTC) - timedelta(seconds=30)
    assert await op2.try_acquire_or_renew() is False
    assert op2.is_leader is False

    # op1 stops renewing; once op2 has seen the same lease unchanged for longer than its
    # duration, op2 takes over.
    op2._observed_at_monotonic -= 11
    assert await op2.try_acquire_or_renew() is True
    assert op2.is_leader is True

    # op1 detects loss of leadership on next cycle
    assert await op1.try_acquire_or_renew() is False
    assert op1.is_leader is False

    # 409 optimistic-lock conflict yields leadership cleanly
    api.conflict_next = True
    assert await op2.try_acquire_or_renew() is False
    assert op2.is_leader is False


# -------------------------------------------- lease leadership


async def test_leader_recovery_after_local_lease_lapse_fires_on_change() -> None:
    lease = SimpleNamespace(
        spec=SimpleNamespace(
            holder_identity="op-1",
            renew_time=datetime.now(UTC),
            lease_duration_seconds=15,
            acquire_time=datetime.now(UTC),
        )
    )

    class _Api:
        async def read_namespaced_lease(self, **_kw: Any) -> Any:
            return lease

        async def replace_namespaced_lease(self, **_kw: Any) -> Any:
            return lease

    changes: list[bool] = []
    elector = LeaseLeaderElector(
        identity="op-1", lease_duration_seconds=15, on_change=changes.append
    )
    elector._coord_api = _Api()  # type: ignore[assignment]

    assert await elector.try_acquire_or_renew() is True
    elector._notify()
    assert changes == [True]

    # Simulate local monotonic expiry while _reported_leader stays True (no intermediate _notify).
    elector._lease_expires_monotonic -= 30.0
    assert elector.is_leader is False

    # Renew succeeds: must fire on_change(True) again so catch-up reconcile runs!
    assert await elector.try_acquire_or_renew() is True
    elector._notify()
    assert changes == [True, True]


async def test_standby_records_observed_time_after_read_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow read_namespaced_lease latency must not shave seconds off the standby wait."""
    clock = [100.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr("voiceplane_operator.leader.time.monotonic", fake_monotonic)

    lease = SimpleNamespace(
        spec=SimpleNamespace(
            holder_identity="op-1",
            renew_time=datetime.now(UTC),
            lease_duration_seconds=15,
            acquire_time=datetime.now(UTC),
        )
    )

    class _SlowApi:
        replaced = 0

        async def read_namespaced_lease(self, **_kw: Any) -> Any:
            # First read takes 4.5s; second read starts at 116.0 and finishes at 120.5.
            clock[0] += 4.5
            return lease

        async def replace_namespaced_lease(self, **_kw: Any) -> Any:
            self.replaced += 1
            return lease

    api = _SlowApi()
    standby = LeaseLeaderElector(identity="op-2", lease_duration_seconds=15)
    standby._coord_api = api  # type: ignore[assignment]

    # First read: started at 100.0, finished at 104.5 -> _observed_at_monotonic must be 104.5.
    assert await standby.try_acquire_or_renew() is False
    assert standby._observed_at_monotonic == 104.5

    # Advance to 116.0 (only 11.5s since 104.5, though 16.0s since 100.0!): must NOT take over!
    clock[0] = 116.0
    assert await standby.try_acquire_or_renew() is False
    assert api.replaced == 0

    # Advance to 120.0 (15.5s strictly after 104.5): now takeover is allowed.
    clock[0] = 120.0
    assert await standby.try_acquire_or_renew() is True
    assert api.replaced == 1
