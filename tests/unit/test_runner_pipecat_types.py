"""Unit tests verifying strict isinstance() compatibility with native pipecat.runner.types."""

from __future__ import annotations

import pipecat.runner.types as pipecat_types
from pipecat_k8s_runner.types import (
    CallData,
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    RunnerArguments,
    SmallWebRTCRunnerArguments,
    WebSocketRunnerArguments,
)


def test_runner_arguments_strict_isinstance_with_pipecat_ai() -> None:
    base = RunnerArguments(session_id="s-base", body={"k": "v"}, idle_timeout_seconds=120)
    assert isinstance(base, pipecat_types.RunnerArguments)
    assert base.pipeline_idle_timeout_secs == 120.0
    assert base.handle_sigint is False
    assert base.handle_sigterm is False

    lk = LiveKitRunnerArguments(
        room_name="room-1",
        url="ws://livekit:7880",
        token="jwt-1",
        session_id="s-lk",
        body={"user": "bob"},
    )
    assert isinstance(lk, pipecat_types.LiveKitRunnerArguments)
    assert isinstance(lk, pipecat_types.RunnerArguments)
    assert lk.room_name == "room-1"

    daily = DailyRunnerArguments(
        room_url="https://demo.daily.co/room-1",
        token="tok-1",
        session_id="s-daily",
    )
    assert isinstance(daily, pipecat_types.DailyRunnerArguments)
    assert isinstance(daily, pipecat_types.RunnerArguments)

    ws = WebSocketRunnerArguments(
        websocket=object(),
        transport_type="twilio",
        session_id="s-ws",
        call_data=CallData.model_validate({"call_id": "CA123", "stream_id": "MZ456"}),
    )
    assert isinstance(ws, pipecat_types.WebSocketRunnerArguments)
    assert isinstance(ws, pipecat_types.RunnerArguments)
    assert ws.call_data is not None
    assert ws.call_data.call_id == "CA123"
    assert ws.call_data["stream_id"] == "MZ456"

    webrtc = SmallWebRTCRunnerArguments(
        session_id="s-webrtc",
        offer_sdp="v=0...",
        ice_servers=[{"urls": ["stun:stun.l.google.com:19302"]}],
    )
    assert isinstance(webrtc, pipecat_types.SmallWebRTCRunnerArguments)
    assert isinstance(webrtc, pipecat_types.RunnerArguments)
