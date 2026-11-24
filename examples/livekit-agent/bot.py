"""Reference LiveKit + Multi-Transport Pipecat agent with model prewarm hook.

Runs with the full Pipecat LiveKit voice pipeline when `pipecat-ai[livekit]` and AI provider
keys are configured. When AI provider keys are absent, it still connects to the real LiveKit
room using the official `livekit` Python RTC SDK, publishes a live audio track, and responds
to data-channel messages so you can verify real end-to-end LiveKit calls on `kind`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import struct
from typing import Any

from fastapi import FastAPI
from pipecat.runner.types import (
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    RunnerArguments,
    SmallWebRTCRunnerArguments,
    WebSocketRunnerArguments,
)

logger = logging.getLogger("example.livekit_agent")

_PREWARMED_MODELS: dict[str, Any] = {}


async def prewarm() -> None:
    """Executed during pod Pending -> Warm phase before accepting any call."""
    logger.info("Prewarming local VAD / LiveKit RTC resources...")
    try:
        import livekit.rtc as rtc  # type: ignore[import-not-found]

        _PREWARMED_MODELS["livekit_rtc"] = rtc
        logger.info("Prewarmed livekit.rtc SDK")
    except Exception:
        logger.warning("livekit.rtc not installed; LiveKit RTC join disabled")

    try:
        from pipecat.audio.vad.silero import SileroVADAnalyzer  # type: ignore[import-not-found]

        _PREWARMED_MODELS["vad"] = SileroVADAnalyzer()
        logger.info("Prewarmed SileroVADAnalyzer into memory")
    except Exception:
        _PREWARMED_MODELS["vad"] = "mock-vad-ready"


def register_routes(app: FastAPI) -> None:
    """Optional custom per-session HTTP endpoint proxied via /v1/public/{agent}/sessions/{id}/ping."""

    @app.get("/ping")
    async def session_ping() -> dict[str, Any]:
        return {
            "pong": True,
            "agent": os.getenv("PIPECAT_AGENT_NAME", "example-livekit-agent"),
            "revision": os.getenv("PIPECAT_REVISION", "dev"),
            "prewarmed": bool(_PREWARMED_MODELS),
            "livekitRtcReady": "livekit_rtc" in _PREWARMED_MODELS,
        }


async def _run_pipecat_livekit_pipeline(args: LiveKitRunnerArguments) -> bool:
    """Attempt to launch a real Pipecat LiveKit voice pipeline if provider keys are present."""
    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        return False
    try:
        from pipecat.pipeline.pipeline import Pipeline  # type: ignore[import-not-found]
        from pipecat.pipeline.runner import PipelineRunner  # type: ignore[import-not-found]
        from pipecat.pipeline.task import PipelineParams, PipelineTask  # type: ignore[import-not-found]
        from pipecat.services.deepgram.stt import DeepgramSTTService  # type: ignore[import-not-found]
        from pipecat.services.deepgram.tts import DeepgramTTSService  # type: ignore[import-not-found]
        from pipecat.services.openai.llm import OpenAILLMService  # type: ignore[import-not-found]
        from pipecat.transports.livekit.transport import (  # type: ignore[import-not-found]
            LiveKitParams,
            LiveKitTransport,
        )

        transport = LiveKitTransport(
            url=args.url,
            token=args.token,
            room_name=args.room_name,
            params=LiveKitParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                vad_analyzer=_PREWARMED_MODELS.get("vad")
                if not isinstance(_PREWARMED_MODELS.get("vad"), str)
                else None,
            ),
        )
        stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])
        llm = OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"])
        tts = DeepgramTTSService(api_key=os.environ["DEEPGRAM_API_KEY"])

        pipeline = Pipeline([transport.input(), stt, llm, tts, transport.output()])
        task = PipelineTask(
            pipeline,
            params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        )

        async def watch_cancel() -> None:
            await args.cancel_event.wait()
            await task.cancel()

        watcher = asyncio.create_task(watch_cancel())
        try:
            runner = PipelineRunner(handle_sigint=False)
            await runner.run(task)
        finally:
            watcher.cancel()
        return True
    except ImportError:
        return False


async def _run_livekit_rtc_agent(args: LiveKitRunnerArguments) -> None:
    """Join the LiveKit room over WebRTC, publish a 48kHz audio track, and echo data packets."""
    rtc = _PREWARMED_MODELS.get("livekit_rtc")
    if rtc is None:
        hold = float(args.body.get("holdSeconds", 120))
        try:
            await asyncio.wait_for(args.cancel_event.wait(), timeout=hold)
        except TimeoutError:
            pass
        return

    room = rtc.Room()
    loop = asyncio.get_running_loop()

    @room.on("participant_connected")
    def on_participant_connected(participant: Any) -> None:
        logger.info("Caller joined LiveKit room=%s identity=%s", args.room_name, participant.identity)
        greeting = json.dumps(
            {
                "event": "agent_greeting",
                "sessionId": args.session_id,
                "room": args.room_name,
                "message": "Hello from pre-warmed Pipecat Kubernetes agent!",
            }
        ).encode("utf-8")
        loop.create_task(room.local_participant.publish_data(greeting, reliable=True))

    @room.on("data_received")
    def on_data_received(packet: Any) -> None:
        text = bytes(packet.data).decode("utf-8", errors="replace")
        logger.info("Received LiveKit data message in room=%s: %s", args.room_name, text)
        reply = json.dumps(
            {"event": "agent_echo", "sessionId": args.session_id, "echo": text}
        ).encode("utf-8")
        loop.create_task(room.local_participant.publish_data(reply, reliable=True))

    await room.connect(args.url, args.token)
    logger.info(
        "Bot CONNECTED to LiveKit room=%s as %s",
        args.room_name,
        room.local_participant.identity,
    )

    # Publish a real 48kHz mono audio track and emit a brief greeting chime
    sample_rate = 48000
    channels = 1
    source = rtc.AudioSource(sample_rate, channels)
    track = rtc.LocalAudioTrack.create_audio_track("agent-voice", source)
    options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    await room.local_participant.publish_track(track, options)
    logger.info("Published live audio track 'agent-voice' in room=%s", args.room_name)

    async def stream_audio_loop() -> None:
        samples_per_frame = sample_rate // 50  # 20ms frames
        phase = 0.0
        frame_idx = 0
        while not args.cancel_event.is_set():
            # Soft 440Hz greeting chime for first 0.5s, then silence keepalive frames
            if frame_idx < 25:
                pcm = []
                for _ in range(samples_per_frame):
                    val = int(4000 * math.sin(phase))
                    pcm.append(val)
                    phase += 2.0 * math.pi * 440.0 / sample_rate
                data = struct.pack(f"<{samples_per_frame}h", *pcm)
            else:
                data = bytes(samples_per_frame * 2)
            frame = rtc.AudioFrame(
                data=data,
                sample_rate=sample_rate,
                num_channels=channels,
                samples_per_channel=samples_per_frame,
            )
            await source.capture_frame(frame)
            frame_idx += 1
            await asyncio.sleep(0.02)

    audio_task = asyncio.create_task(stream_audio_loop())
    hold = float(args.body.get("holdSeconds", 180))
    try:
        await asyncio.wait_for(args.cancel_event.wait(), timeout=hold)
    except TimeoutError:
        pass
    finally:
        audio_task.cancel()
        await asyncio.gather(audio_task, return_exceptions=True)
        await room.disconnect()
        logger.info("Bot disconnected cleanly from LiveKit room=%s", args.room_name)


async def bot(runner_args: RunnerArguments) -> None:
    """Universal multi-transport Pipecat bot entrypoint."""
    match runner_args:
        case LiveKitRunnerArguments():
            logger.info(
                "Starting LiveKit session=%s room=%s url=%s",
                runner_args.session_id,
                runner_args.room_name,
                runner_args.url,
            )
            ran_full = await _run_pipecat_livekit_pipeline(runner_args)
            if not ran_full:
                await _run_livekit_rtc_agent(runner_args)

        case WebSocketRunnerArguments():
            ws = runner_args.websocket
            logger.info(
                "Starting WebSocket session=%s type=%s",
                runner_args.session_id,
                runner_args.transport_type,
            )
            await ws.send_text(
                json.dumps(
                    {
                        "event": "ready",
                        "sessionId": runner_args.session_id,
                        "transport": runner_args.transport_type,
                    }
                )
            )
            while not runner_args.cancel_event.is_set():
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("text") is not None:
                    await ws.send_text(
                        json.dumps({"echo": msg["text"], "sessionId": runner_args.session_id})
                    )
                elif msg.get("bytes") is not None:
                    await ws.send_bytes(msg["bytes"])

        case DailyRunnerArguments():
            logger.info(
                "Starting Daily session=%s room=%s",
                runner_args.session_id,
                runner_args.room_url,
            )
            hold = float(runner_args.body.get("holdSeconds", 60))
            try:
                await asyncio.wait_for(runner_args.cancel_event.wait(), timeout=hold)
            except TimeoutError:
                pass

        case SmallWebRTCRunnerArguments():
            logger.info("Handling SmallWebRTC SDP offer for session=%s", runner_args.session_id)
            runner_args.set_answer(sdp=runner_args.offer_sdp, sdp_type="answer")
            hold = float(runner_args.body.get("holdSeconds", 30))
            try:
                await asyncio.wait_for(runner_args.cancel_event.wait(), timeout=hold)
            except TimeoutError:
                pass

        case _:
            raise ValueError(f"Unsupported runner arguments: {type(runner_args)}")
