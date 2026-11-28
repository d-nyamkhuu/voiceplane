// Inline bot.py the UI suite deploys onto voiceplane/runner-base: it joins the LiveKit room,
// publishes a 440 Hz tone (so the Playground's "Agent Audio" meter moves) and stays until the
// session is cancelled, the room closes, or 120 s pass. When the agent records calls, the tone
// also goes into the session's recording. No AI provider keys needed.
export const TONE_BOT = `
from __future__ import annotations

import asyncio
import contextlib
import math
import struct
from typing import Any

from livekit import rtc
from voiceplane_runner.types import LiveKitRunnerArguments


async def bot(runner_args: Any) -> None:
    assert isinstance(runner_args, LiveKitRunnerArguments)
    room = rtc.Room()
    ended = asyncio.Event()

    @room.on("disconnected")
    def _on_disc(*_a: Any) -> None:
        ended.set()

    await room.connect(runner_args.url, runner_args.token)
    if runner_args.timeline:
        runner_args.timeline.record(
            category="transcript", event_type="bot.transcript", actor="bot",
            title="Greeting", text="Tone bot joined the room",
        )
    source = rtc.AudioSource(sample_rate=48000, num_channels=1)
    track = rtc.LocalAudioTrack.create_audio_track("bot-tone", source)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )

    # With spec.observability.autoRecord the runner hands us a recorder; feed it the tone.
    recorder = getattr(runner_args.timeline, "audio_recorder", None) if runner_args.timeline else None

    async def pump() -> None:
        sr, n, phase = 48000, 960, 0.0
        step = 2.0 * math.pi * 440.0 / sr
        while not runner_args.cancel_event.is_set() and not ended.is_set():
            buf = bytearray(n * 2)
            for i in range(n):
                struct.pack_into("<h", buf, i * 2, int(8000 * math.sin(phase)))
                phase += step
            if recorder is not None:
                recorder.append_frame(bytes(buf), sample_rate=sr, track="bot")
            await source.capture_frame(
                rtc.AudioFrame(data=bytes(buf), sample_rate=sr, num_channels=1, samples_per_channel=n)
            )
            await asyncio.sleep(0.018)

    pumping = asyncio.create_task(pump())
    waits = {
        asyncio.create_task(runner_args.cancel_event.wait()),
        asyncio.create_task(ended.wait()),
    }
    try:
        await asyncio.wait(waits, timeout=120.0, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (pumping, *waits):
            t.cancel()
        with contextlib.suppress(Exception):
            await room.disconnect()
`;

// A bot that finishes on its own almost immediately, without ever joining the room (like a
// script that crashes or returns early). The Playground must notice the session ended.
export const QUICK_EXIT_BOT = `
import asyncio
from typing import Any


async def bot(runner_args: Any) -> None:
    await asyncio.sleep(1.0)
`;

// Inline bot.py for the WebSocket and simulated-carrier (PSTN) transports: accepts the socket the
// runner hands it, drains whatever the browser sends (PCM frames, carrier JSON events) and stays
// until the session is cancelled, the socket closes, or 120 s pass. No AI provider keys needed.
export const WS_SINK_BOT = `
from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from voiceplane_runner.types import WebSocketRunnerArguments


async def bot(runner_args: Any) -> None:
    assert isinstance(runner_args, WebSocketRunnerArguments)
    ws = runner_args.websocket

    async def drain() -> None:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    tasks = {
        asyncio.create_task(drain()),
        asyncio.create_task(runner_args.cancel_event.wait()),
    }
    try:
        await asyncio.wait(tasks, timeout=120, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        with contextlib.suppress(Exception):
            await ws.close()
`;
