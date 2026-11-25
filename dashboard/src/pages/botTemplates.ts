export interface BotTemplate {
  id: string;
  label: string;
  description: string;
  code: string;
}

export const BOT_TEMPLATES: BotTemplate[] = [
  {
    id: "openai-deepgram",
    label: "OpenAI + Deepgram LiveKit Voice Bot",
    description: "Full real-time STT → LLM → TTS Pipecat pipeline over LiveKit WebRTC.",
    code: `"""Pipecat LiveKit Voice Agent (OpenAI LLM + Deepgram STT/TTS)."""

from __future__ import annotations

import asyncio
import logging
import os

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.runner.types import LiveKitRunnerArguments, RunnerArguments
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.livekit.transport import LiveKitParams, LiveKitTransport

logger = logging.getLogger("pipecat.bot")


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, LiveKitRunnerArguments):
        raise ValueError(f"Expected LiveKitRunnerArguments, got {type(runner_args)}")

    transport = LiveKitTransport(
        url=runner_args.url,
        token=runner_args.token,
        room_name=runner_args.room_name,
        params=LiveKitParams(audio_in_enabled=True, audio_out_enabled=True),
    )

    stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])
    llm = OpenAILLMService(
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    )
    tts = DeepgramTTSService(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        voice=os.getenv("DEEPGRAM_VOICE", "aura-2-thalia-en"),
    )

    pipeline = Pipeline([transport.input(), stt, llm, tts, transport.output()])
    task = PipelineTask(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[runner_args.create_timeline_observer()],
    )

    @transport.event_handler("on_participant_left")
    async def on_left(_transport, _participant_id, _reason=None):
        await task.cancel()

    watcher = asyncio.create_task(runner_args.cancel_event.wait())
    watcher.add_done_callback(lambda _: asyncio.create_task(task.cancel()))
    try:
        await PipelineRunner(handle_sigint=False).run(task)
    finally:
        watcher.cancel()
`
  },
  {
    id: "livekit-echo",
    label: "LiveKit Voice Echo Test Bot (No API Keys)",
    description: "Joins LiveKit, plays a greeting chime, and echoes caller mic audio back.",
    code: `"""Zero-API-key LiveKit WebRTC voice echo agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import struct
import livekit.rtc as rtc
from pipecat.runner.types import LiveKitRunnerArguments, RunnerArguments


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, LiveKitRunnerArguments):
        await runner_args.cancel_event.wait()
        return

    room = rtc.Room()
    ended = asyncio.Event()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=400)
    reader_tasks: list[asyncio.Task[None]] = []
    sr, spf = 48000, 960

    @room.on("participant_connected")
    def on_join(_p):
        msg = json.dumps({"event": "agent_greeting", "message": "Hello from inline bot.py!"}).encode()
        loop.create_task(room.local_participant.publish_data(msg, reliable=True))

    @room.on("participant_disconnected")
    def on_leave(_p):
        if not room.remote_participants:
            ended.set()

    @room.on("track_subscribed")
    def on_track_subscribed(track: rtc.Track, _pub, _participant):
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return

        async def read_audio() -> None:
            buf = bytearray()
            frame_bytes = spf * 2
            async for event in rtc.AudioStream(track, sample_rate=sr, num_channels=1):
                buf.extend(bytes(event.frame.data))
                while len(buf) >= frame_bytes:
                    chunk = bytes(buf[:frame_bytes])
                    del buf[:frame_bytes]
                    if queue.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            queue.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        queue.put_nowait(chunk)

        reader_tasks.append(loop.create_task(read_audio()))

    await room.connect(runner_args.url, runner_args.token)
    source = rtc.AudioSource(sr, 1)
    track = rtc.LocalAudioTrack.create_audio_track("agent-voice", source)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )

    async def stream_loop():
        silence = bytes(spf * 2)
        for i in range(15):
            pcm = [int(6000 * math.sin(2 * math.pi * 523.25 * (i * spf + j) / sr)) for j in range(spf)]
            await source.capture_frame(rtc.AudioFrame(struct.pack(f"<{spf}h", *pcm), sr, 1, spf))
            await asyncio.sleep(0.02)
        while not runner_args.cancel_event.is_set() and not ended.is_set():
            data = queue.get_nowait() if not queue.empty() else silence
            await source.capture_frame(rtc.AudioFrame(data, sr, 1, spf))
            await asyncio.sleep(0.02)

    t = asyncio.create_task(stream_loop())
    c = asyncio.create_task(runner_args.cancel_event.wait())
    e = asyncio.create_task(ended.wait())
    try:
        await asyncio.wait({c, e}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (t, c, e, *reader_tasks):
            task.cancel()
        await room.disconnect()
`
  },
  {
    id: "smallwebrtc-echo",
    label: "Generic WebRTC Voice Echo Bot (Free STUN / WHIP)",
    description: "Direct P2P WebRTC bot using SmallWebRTCTransport—works with any free STUN/TURN provider or WHIP client with zero API keys.",
    code: `"""Zero-API-key Generic WebRTC (SmallWebRTC / WHIP) voice echo agent."""

from __future__ import annotations

import asyncio
import contextlib
import math
import struct

from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    OutputAudioRawFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments, SmallWebRTCRunnerArguments
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport


def _chime_pcm16(sample_rate: int = 16000) -> bytes:
    samples = []
    for freq, dur in ((523.25, 0.14), (659.25, 0.2)):
        n = int(sample_rate * dur)
        for i in range(n):
            val = int(6500 * math.sin(2.0 * math.pi * freq * i / sample_rate))
            samples.append(max(-32768, min(32767, val)))
    return struct.pack(f"<{len(samples)}h", *samples)


class EchoProcessor(FrameProcessor):
    def __init__(self) -> None:
        super().__init__()
        self._buf = bytearray()
        self._quiet = 0
        self._speaking = False

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            n = len(frame.audio) // 2
            samples = struct.unpack(f"<{n}h", frame.audio[: n * 2]) if n else ()
            rms = math.sqrt(sum(s * s for s in samples) / n) if n else 0.0
            if rms >= 280.0:
                self._speaking = True
                self._quiet = 0
                self._buf.extend(frame.audio)
            elif self._speaking:
                self._buf.extend(frame.audio)
                self._quiet += 1
                if self._quiet >= 20:
                    pcm = bytes(self._buf)
                    self._buf.clear()
                    self._speaking = False
                    self._quiet = 0
                    await self.push_frame(
                        OutputAudioRawFrame(audio=pcm, sample_rate=frame.sample_rate or 16000, num_channels=1)
                    )
            return
        await self.push_frame(frame, direction)


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, SmallWebRTCRunnerArguments):
        raise ValueError(f"Expected SmallWebRTCRunnerArguments, got {type(runner_args)}")

    transport = SmallWebRTCTransport(
        webrtc_connection=runner_args.webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        ),
    )

    pipeline = Pipeline([transport.input(), EchoProcessor(), transport.output()])
    task = PipelineTask(pipeline, params=PipelineParams(enable_metrics=True))

    @transport.event_handler("on_client_connected")
    async def on_connected(_tr, _client=None):
        await asyncio.sleep(0.3)
        await task.queue_frame(OutputAudioRawFrame(audio=_chime_pcm16(), sample_rate=16000, num_channels=1))
        with contextlib.suppress(Exception):
            await task.queue_frame(
                OutputTransportMessageUrgentFrame(
                    message={"event": "agent_greeting", "message": "Connected via Generic WebRTC!"}
                )
            )

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_tr, _client=None):
        await task.cancel()

    watcher = asyncio.create_task(runner_args.cancel_event.wait())
    watcher.add_done_callback(lambda _: asyncio.create_task(task.cancel()))
    try:
        await PipelineRunner(handle_sigint=False).run(task)
    finally:
        watcher.cancel()
`
  },
  {
    id: "smallwebrtc-ai",
    label: "Generic WebRTC AI Voice Bot (OpenAI + Deepgram)",
    description: "Full STT → LLM → TTS Pipecat voice pipeline over direct SmallWebRTC / WHIP with any STUN/TURN provider.",
    code: `"""Pipecat Generic WebRTC (SmallWebRTC / WHIP) AI Voice Agent."""

from __future__ import annotations

import asyncio
import os

from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.runner.types import RunnerArguments, SmallWebRTCRunnerArguments
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.deepgram.tts import DeepgramTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, SmallWebRTCRunnerArguments):
        raise ValueError(f"Expected SmallWebRTCRunnerArguments, got {type(runner_args)}")

    transport = SmallWebRTCTransport(
        webrtc_connection=runner_args.webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        ),
    )

    stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])
    llm = OpenAILLMService(
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    )
    tts = DeepgramTTSService(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        voice=os.getenv("DEEPGRAM_VOICE", "aura-2-thalia-en"),
    )

    pipeline = Pipeline([transport.input(), stt, llm, tts, transport.output()])
    task = PipelineTask(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[runner_args.create_timeline_observer()],
    )

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(_tr, _client=None):
        await task.cancel()

    watcher = asyncio.create_task(runner_args.cancel_event.wait())
    watcher.add_done_callback(lambda _: asyncio.create_task(task.cancel()))
    try:
        await PipelineRunner(handle_sigint=False).run(task)
    finally:
        watcher.cancel()
`
  },
  {
    id: "websocket-echo",
    label: "WebSocket Audio / Text Bot",
    description: "Handles text JSON messages and binary PCM audio streams over /ws/{sessionId}.",
    code: `"""Lightweight WebSocket Pipecat agent."""

from __future__ import annotations

import json
from pipecat.runner.types import RunnerArguments, WebSocketRunnerArguments


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, WebSocketRunnerArguments):
        await runner_args.cancel_event.wait()
        return

    ws = runner_args.websocket
    await ws.send_text(json.dumps({"event": "ready", "source": "inline-bot.py"}))
    while not runner_args.cancel_event.is_set():
        msg = await ws.receive()
        if msg.get("type") == "websocket.disconnect":
            break
        if msg.get("text") is not None:
            await ws.send_text(json.dumps({"echo": msg["text"]}))
        elif msg.get("bytes") is not None:
            await ws.send_bytes(msg["bytes"])
`
  }
];
