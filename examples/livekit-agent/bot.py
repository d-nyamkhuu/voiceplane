"""Reference LiveKit + Multi-Transport Pipecat agent with model prewarm hook.

Runs with the full Pipecat LiveKit voice pipeline when `pipecat-ai[livekit]` and AI provider
keys are configured. When AI provider keys are absent, it still connects to the real LiveKit
room using the official `livekit` Python RTC SDK, publishes a live audio track, and responds
to data-channel messages so you can verify real end-to-end LiveKit calls on `kind`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import os
import struct
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI
from voiceplane_runner.types import (
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    MOQRunnerArguments,
    RunnerArguments,
    SIPRunnerArguments,
    SmallWebRTCRunnerArguments,
    WebSocketRunnerArguments,
)

logger = logging.getLogger("example.livekit_agent")

_PREWARMED_MODELS: dict[str, Any] = {}


def _safe_hold_seconds(body: dict[str, Any], default: float) -> float:
    try:
        val = float(body.get("holdSeconds", default))
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(val):
        return float(default)
    return max(1.0, min(val, 14400.0))


def _is_daily_room_url(room_url: str) -> bool:
    parsed = urlparse(room_url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "daily.co" or host.endswith(".daily.co"))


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
    """Custom per-session HTTP endpoint proxied via /v1/public/{agent}/sessions/{id}/ping."""

    @app.get("/ping")
    async def session_ping() -> dict[str, Any]:
        return {
            "pong": True,
            "agent": os.getenv("VOICEPLANE_AGENT_NAME", "example-livekit-agent"),
            "revision": os.getenv("VOICEPLANE_REVISION", "dev"),
            "prewarmed": bool(_PREWARMED_MODELS),
            "livekitRtcReady": "livekit_rtc" in _PREWARMED_MODELS,
        }


_SYSTEM_PROMPT = (
    "You are a friendly voice assistant on a phone or web call. Keep replies short, spoken "
    "and conversational; never use markdown or lists."
)


def _prewarmed_vad() -> Any:
    vad = _PREWARMED_MODELS.get("vad")
    return None if isinstance(vad, str) else vad


def build_ai_voice_pipeline(transport: Any, vad_analyzer: Any = None) -> Any:
    """Build the STT -> LLM -> TTS conversation pipeline used by every AI-backed transport.

    Pipecat 1.x LLM services only generate a reply for an ``LLMContextFrame``, which the user
    context aggregator emits at the end of each user turn; the assistant aggregator records the
    bot's reply back into the shared context. VAD belongs to the user aggregator (transport
    params no longer take a ``vad_analyzer``).
    """
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair,
        LLMUserAggregatorParams,
    )
    from pipecat.services.deepgram.stt import DeepgramSTTService
    from pipecat.services.deepgram.tts import DeepgramTTSService
    from pipecat.services.openai.llm import OpenAILLMService

    stt = DeepgramSTTService(api_key=os.environ["DEEPGRAM_API_KEY"])
    llm = OpenAILLMService(api_key=os.environ["OPENAI_API_KEY"])
    tts = DeepgramTTSService(api_key=os.environ["DEEPGRAM_API_KEY"])
    context = LLMContext(messages=[{"role": "system", "content": _SYSTEM_PROMPT}])
    aggregators = LLMContextAggregatorPair(
        context, user_params=LLMUserAggregatorParams(vad_analyzer=vad_analyzer)
    )
    return Pipeline(
        [
            transport.input(),
            stt,
            aggregators.user(),
            llm,
            tts,
            transport.output(),
            aggregators.assistant(),
        ]
    )


def _new_pipeline_worker(pipeline: Any, runner_args: RunnerArguments) -> Any:
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker

    return PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[runner_args.create_timeline_observer()],
    )


async def _run_pipeline_worker(worker: Any) -> None:
    from pipecat.workers.runner import WorkerRunner

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await runner.run()


async def _run_pipecat_livekit_pipeline(runner_args: LiveKitRunnerArguments) -> bool:
    """Attempt to launch a real Pipecat LiveKit voice pipeline if provider keys are present."""
    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        return False
    try:
        from pipecat.transports.livekit.transport import (  # type: ignore[import-not-found]
            LiveKitParams,
            LiveKitTransport,
        )

        transport = LiveKitTransport(
            url=runner_args.url,
            token=runner_args.token,
            room_name=runner_args.room_name,
            params=LiveKitParams(audio_in_enabled=True, audio_out_enabled=True),
        )
        pipeline = build_ai_voice_pipeline(transport, vad_analyzer=_prewarmed_vad())
        task = _new_pipeline_worker(pipeline, runner_args)

        caller_joined = asyncio.Event()
        call_ended = asyncio.Event()

        try:

            @transport.event_handler("on_first_participant_joined")
            async def _on_first_joined(_transport: Any, participant_id: str) -> None:
                logger.info(
                    "Caller joined Pipecat LiveKit room=%s id=%s",
                    runner_args.room_name,
                    participant_id,
                )
                caller_joined.set()

            @transport.event_handler("on_participant_left")
            async def _on_participant_left(
                _transport: Any, participant_id: str, reason: Any = None
            ) -> None:
                logger.info(
                    "Caller left Pipecat LiveKit room=%s id=%s (reason=%s); ending session",
                    runner_args.room_name,
                    participant_id,
                    reason,
                )
                call_ended.set()
                await task.cancel()

            @transport.event_handler("on_client_disconnected")
            async def _on_client_disconnected(_transport: Any, _participant: Any = None) -> None:
                logger.info(
                    "LiveKit client disconnected from room=%s; ending session",
                    runner_args.room_name,
                )
                call_ended.set()
                await task.cancel()
        except Exception:
            logger.debug("Optional LiveKit transport disconnect hooks unavailable", exc_info=True)

        async def watch_cancel() -> None:
            cancel_task = asyncio.create_task(runner_args.cancel_event.wait())
            ended_task = asyncio.create_task(call_ended.wait())
            idle_timeout = _safe_hold_seconds(
                runner_args.body, runner_args.idle_timeout_seconds or 300
            )

            async def watch_idle_no_join() -> None:
                try:
                    await asyncio.wait_for(caller_joined.wait(), timeout=idle_timeout)
                    # Caller joined; now simply wait until call_ended or cancel_event fires
                    await asyncio.Future()
                except TimeoutError:
                    logger.info(
                        "No caller joined LiveKit room=%s within %.0fs; ending session",
                        runner_args.room_name,
                        idle_timeout,
                    )

            idle_task = asyncio.create_task(watch_idle_no_join())
            try:
                await asyncio.wait(
                    {cancel_task, ended_task, idle_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                await task.cancel()
            finally:
                for t in (cancel_task, ended_task, idle_task):
                    t.cancel()

        watcher = asyncio.create_task(watch_cancel())
        try:
            await _run_pipeline_worker(task)
        finally:
            watcher.cancel()
        return True
    except ImportError:
        return False


def _synthesize_chime_frames(
    sample_rate: int = 48000,
    notes: tuple[tuple[float, float], ...] = ((523.25, 0.16), (659.25, 0.22)),
    amplitude: int = 7000,
) -> list[bytes]:
    """Generate smooth fade-in/fade-out 20ms PCM16 mono audio frames for a greeting chime."""
    samples_per_frame = sample_rate // 50  # 20ms
    pcm_samples: list[int] = []
    for freq_hz, dur_s in notes:
        total = int(sample_rate * dur_s)
        fade = max(1, int(sample_rate * 0.02))
        for i in range(total):
            env = 1.0
            if i < fade:
                env = i / fade
            elif i > total - fade:
                env = (total - i) / fade
            val = int(amplitude * env * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            pcm_samples.append(max(-32768, min(32767, val)))
    # Pad to 20ms boundary
    rem = len(pcm_samples) % samples_per_frame
    if rem:
        pcm_samples.extend([0] * (samples_per_frame - rem))
    frames: list[bytes] = []
    for off in range(0, len(pcm_samples), samples_per_frame):
        chunk = pcm_samples[off : off + samples_per_frame]
        frames.append(struct.pack(f"<{samples_per_frame}h", *chunk))
    return frames


def _pcm16_rms(pcm_bytes: bytes) -> float:
    """Compute RMS amplitude (0..32768) of little-endian 16-bit signed PCM audio."""
    n = len(pcm_bytes) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm_bytes[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


async def _run_livekit_rtc_agent(args: LiveKitRunnerArguments) -> None:
    """Join LiveKit over WebRTC, greet with audio, subscribe to caller mic, and echo speech back."""
    rtc = _PREWARMED_MODELS.get("livekit_rtc")
    if rtc is None:
        hold = _safe_hold_seconds(args.body, 120)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(args.cancel_event.wait(), timeout=hold)
        return

    room = rtc.Room()
    loop = asyncio.get_running_loop()
    caller_joined = asyncio.Event()
    call_ended = asyncio.Event()

    sample_rate = 48000
    channels = 1
    samples_per_frame = sample_rate // 50  # 20ms
    silence_frame = bytes(samples_per_frame * 2)
    playback_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1000)
    subscriber_tasks: list[asyncio.Task[None]] = []

    def _enqueue_frames(frames: list[bytes]) -> None:
        for raw in frames:
            if len(raw) != samples_per_frame * 2:
                continue
            try:
                playback_queue.put_nowait(raw)
            except asyncio.QueueFull:
                break

    def _publish_event(payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        loop.create_task(room.local_participant.publish_data(encoded, reliable=True))

    async def _greet_caller(identity: str) -> None:
        # Wait briefly so the browser finishes WebRTC ICE/DTLS & subscribes to our audio track
        await asyncio.sleep(1.1)
        if call_ended.is_set() or args.cancel_event.is_set():
            return
        _enqueue_frames(_synthesize_chime_frames(sample_rate))
        _publish_event(
            {
                "event": "agent_greeting",
                "sessionId": args.session_id,
                "room": args.room_name,
                "caller": identity,
                "mode": "voice_loopback_demo",
                "message": (
                    "Connected! Playing greeting chime. Speak into your mic to test live "
                    "voice loopback (add OPENAI_API_KEY + DEEPGRAM_API_KEY in AI Providers "
                    "for full LLM conversation)."
                ),
            }
        )

    async def _consume_caller_audio(track: Any, participant_id: str) -> None:
        """Read incoming caller mic audio via LiveKit AudioStream and echo spoken utterances."""
        audio_stream = rtc.AudioStream(track, sample_rate=sample_rate, num_channels=channels)
        speech_buf: list[bytes] = []
        speaking = False
        quiet_frames = 0
        rms_threshold = 280.0
        min_speech_frames = 8  # ~160ms
        end_silence_frames = 25  # ~500ms pause triggers echo playback
        max_utterance_frames = 500  # 10s safety cap
        pcm_carry = bytearray()
        frame_bytes = samples_per_frame * 2

        try:
            async for event in audio_stream:
                if args.cancel_event.is_set() or call_ended.is_set():
                    break
                frame = event.frame
                raw = bytes(frame.data)
                if not raw:
                    continue
                pcm_carry.extend(raw)
                while len(pcm_carry) >= frame_bytes:
                    chunk = bytes(pcm_carry[:frame_bytes])
                    del pcm_carry[:frame_bytes]
                    rms = _pcm16_rms(chunk)
                    if rms >= rms_threshold:
                        if not speaking:
                            speaking = True
                            speech_buf.clear()
                            _publish_event(
                                {
                                    "event": "caller_speaking",
                                    "participant": participant_id,
                                    "message": "Hearing your microphone...",
                                }
                            )
                        quiet_frames = 0
                        speech_buf.append(chunk)
                        if len(speech_buf) >= max_utterance_frames:
                            # Flush long utterance
                            dur_ms = len(speech_buf) * 20
                            _publish_event(
                                {
                                    "event": "agent_speaking",
                                    "durationMs": dur_ms,
                                    "message": f"Echoing {dur_ms / 1000:.1f}s of mic audio back",
                                }
                            )
                            _enqueue_frames(list(speech_buf))
                            speech_buf.clear()
                            speaking = False
                    elif speaking:
                        speech_buf.append(chunk)
                        quiet_frames += 1
                        if quiet_frames >= end_silence_frames:
                            trimmed = speech_buf[: max(0, len(speech_buf) - quiet_frames + 5)]
                            speech_buf.clear()
                            speaking = False
                            quiet_frames = 0
                            if len(trimmed) >= min_speech_frames:
                                dur_ms = len(trimmed) * 20
                                _publish_event(
                                    {
                                        "event": "agent_speaking",
                                        "durationMs": dur_ms,
                                        "message": (
                                            f"Echoing {dur_ms / 1000:.1f}s of your voice back "
                                            "over LiveKit"
                                        ),
                                    }
                                )
                                _enqueue_frames(
                                    _synthesize_chime_frames(
                                        sample_rate, notes=((659.25, 0.08),), amplitude=3500
                                    )
                                )
                                _enqueue_frames(trimmed)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("AudioStream reader ended for %s", participant_id, exc_info=True)
        finally:
            await audio_stream.aclose()

    @room.on("participant_connected")
    def on_participant_connected(participant: Any) -> None:
        caller_joined.set()
        ident = getattr(participant, "identity", "caller")
        logger.info("Caller joined LiveKit room=%s identity=%s", args.room_name, ident)
        loop.create_task(_greet_caller(ident))

    @room.on("track_subscribed")
    def on_track_subscribed(track: Any, _publication: Any, participant: Any) -> None:
        kind = getattr(track, "kind", None)
        if kind == rtc.TrackKind.KIND_AUDIO:
            ident = getattr(participant, "identity", "caller")
            logger.info(
                "Subscribed to caller audio track from %s in room=%s", ident, args.room_name
            )
            _publish_event(
                {
                    "event": "mic_subscribed",
                    "participant": ident,
                    "message": "Agent subscribed to your microphone audio track",
                }
            )
            subscriber_tasks.append(loop.create_task(_consume_caller_audio(track, ident)))

    @room.on("participant_disconnected")
    def on_participant_disconnected(participant: Any) -> None:
        remaining = len(getattr(room, "remote_participants", {}) or {})
        logger.info(
            "Caller disconnected from LiveKit room=%s identity=%s (remaining=%d)",
            args.room_name,
            getattr(participant, "identity", "unknown"),
            remaining,
        )
        if remaining == 0:
            call_ended.set()

    @room.on("disconnected")
    def on_room_disconnected(*_args: Any) -> None:
        logger.info("Disconnected from LiveKit room=%s; ending session", args.room_name)
        call_ended.set()

    @room.on("data_received")
    def on_data_received(packet: Any) -> None:
        text = bytes(packet.data).decode("utf-8", errors="replace")
        # Caller data may contain transcripts/PII: log only its size at INFO.
        logger.info(
            "Received LiveKit data message in room=%s (%d chars)", args.room_name, len(text)
        )
        logger.debug("LiveKit data message content: %s", text)
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and parsed.get("command") == "ping_audio":
                _enqueue_frames(_synthesize_chime_frames(sample_rate))
                _publish_event(
                    {
                        "event": "agent_chime",
                        "message": "Played 2-tone test chime over LiveKit audio track",
                    }
                )
                return
        except Exception:
            pass
        _publish_event({"event": "agent_echo", "sessionId": args.session_id, "echo": text})

    await room.connect(args.url, args.token)
    existing_participants = getattr(room, "remote_participants", None) or {}
    if existing_participants:
        caller_joined.set()
        for p in existing_participants.values():
            loop.create_task(_greet_caller(getattr(p, "identity", "caller")))
            for pub in (getattr(p, "track_publications", None) or {}).values():
                tr = getattr(pub, "track", None)
                if tr is not None and getattr(tr, "kind", None) == rtc.TrackKind.KIND_AUDIO:
                    subscriber_tasks.append(
                        loop.create_task(
                            _consume_caller_audio(tr, getattr(p, "identity", "caller"))
                        )
                    )
    logger.info(
        "Bot CONNECTED to LiveKit room=%s as %s",
        args.room_name,
        room.local_participant.identity,
    )

    # Publish a real 48kHz mono audio track
    source = rtc.AudioSource(sample_rate, channels)
    track = rtc.LocalAudioTrack.create_audio_track("agent-voice", source)
    options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    await room.local_participant.publish_track(track, options)
    logger.info("Published live audio track 'agent-voice' in room=%s", args.room_name)

    async def stream_audio_loop() -> None:
        while not args.cancel_event.is_set() and not call_ended.is_set():
            try:
                data = playback_queue.get_nowait()
            except asyncio.QueueEmpty:
                data = silence_frame
            frame = rtc.AudioFrame(
                data=data,
                sample_rate=sample_rate,
                num_channels=channels,
                samples_per_channel=samples_per_frame,
            )
            await source.capture_frame(frame)
            await asyncio.sleep(0.02)

    audio_task = asyncio.create_task(stream_audio_loop())
    default_hold = float(min(args.idle_timeout_seconds or 180, 180))
    hold = _safe_hold_seconds(args.body, default_hold)
    cancel_waiter = asyncio.create_task(args.cancel_event.wait())
    ended_waiter = asyncio.create_task(call_ended.wait())
    try:
        done, _ = await asyncio.wait(
            {cancel_waiter, ended_waiter},
            timeout=hold,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done and caller_joined.is_set() and "holdSeconds" not in args.body:
            await asyncio.wait(
                {cancel_waiter, ended_waiter},
                return_when=asyncio.FIRST_COMPLETED,
            )
    finally:
        cancel_waiter.cancel()
        ended_waiter.cancel()
        audio_task.cancel()
        for t in subscriber_tasks:
            t.cancel()
        await asyncio.gather(audio_task, *subscriber_tasks, return_exceptions=True)
        await room.disconnect()
        logger.info("Bot disconnected cleanly from LiveKit room=%s", args.room_name)


def _pcm16_to_ulaw(pcm_bytes: bytes) -> bytes:
    """Convert 16-bit linear PCM to G.711 μ-law using Pipecat's built-in g711 helper."""
    try:
        from pipecat.audio.g711 import pcm_to_ulaw

        return bytes(pcm_to_ulaw(pcm_bytes))
    except Exception:
        return pcm_bytes[: len(pcm_bytes) // 2]


async def _run_telephony_websocket(args: WebSocketRunnerArguments) -> None:
    """Handle all 7 Pipecat telephony Media Streams protocols over WebSocket."""
    ws = args.websocket
    provider = (args.transport_type or "twilio").lower()
    stream_id = ""
    if args.call_data is not None:
        stream_id = str(getattr(args.call_data, "stream_id", "") or "")
    logger.info(
        "Starting telephony WebSocket session=%s provider=%s",
        args.session_id,
        provider,
    )

    chime_8k_pcm = b"".join(_synthesize_chime_frames(sample_rate=8000))
    chime_8k_ulaw = _pcm16_to_ulaw(chime_8k_pcm)
    chime_16k_pcm = b"".join(_synthesize_chime_frames(sample_rate=16000))

    # Genesys AudioHook protocol
    if provider == "genesys":
        seq_out = 0
        while not args.cancel_event.is_set():
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text") is not None:
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type")
                client_seq = int(data.get("seq", 0))
                if mtype == "open":
                    seq_out += 1
                    params = data.get("parameters") or {}
                    media = params.get("media") or [
                        {"type": "audio", "format": "PCMU", "channels": ["external"], "rate": 8000}
                    ]
                    await ws.send_text(
                        json.dumps(
                            {
                                "version": "2",
                                "type": "opened",
                                "id": data.get("id", args.session_id),
                                "seq": seq_out,
                                "clientseq": client_seq,
                                "parameters": {"startPaused": False, "media": media[:1]},
                            }
                        )
                    )
                    await ws.send_bytes(chime_8k_ulaw)
                elif mtype == "ping":
                    seq_out += 1
                    await ws.send_text(
                        json.dumps(
                            {
                                "version": "2",
                                "type": "pong",
                                "id": data.get("id", args.session_id),
                                "seq": seq_out,
                                "clientseq": client_seq,
                                "parameters": {},
                            }
                        )
                    )
                elif mtype == "close":
                    seq_out += 1
                    await ws.send_text(
                        json.dumps(
                            {
                                "version": "2",
                                "type": "closed",
                                "id": data.get("id", args.session_id),
                                "seq": seq_out,
                                "clientseq": client_seq,
                                "parameters": {},
                            }
                        )
                    )
                    break
            elif msg.get("bytes") is not None:
                await ws.send_bytes(msg["bytes"])
        return

    # Jambonz & Vonage: JSON handshake followed by binary PCM frames
    if provider in ("jambonz", "vonage"):
        greeted = False
        while not args.cancel_event.is_set():
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("text") is not None:
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                if not greeted:
                    greeted = True
                    await ws.send_text(
                        json.dumps(
                            {
                                "event": "ready",
                                "provider": provider,
                                "sessionId": args.session_id,
                            }
                        )
                    )
                    await ws.send_bytes(chime_8k_pcm if provider == "jambonz" else chime_16k_pcm)
                elif data.get("type") == "dtmf" or data.get("event") == "dtmf":
                    await ws.send_text(
                        json.dumps({"event": "dtmf_ack", "provider": provider, "data": data})
                    )
            elif msg.get("bytes") is not None:
                await ws.send_bytes(msg["bytes"])
        return

    # Twilio, Telnyx, Plivo, Exotel JSON Media Streams (base64 μ-law 8kHz)
    while not args.cancel_event.is_set():
        msg = await ws.receive()
        if msg.get("type") == "websocket.disconnect":
            break
        if msg.get("text") is None:
            continue
        try:
            data = json.loads(msg["text"])
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        event = data.get("event")
        if event == "connected":
            continue
        if event == "start":
            start_obj = data.get("start") or {}
            stream_id = str(
                data.get("streamSid")
                or data.get("stream_id")
                or start_obj.get("streamSid")
                or start_obj.get("stream_sid")
                or start_obj.get("streamId")
                or stream_id
            )
            payload_b64 = base64.b64encode(chime_8k_ulaw).decode("ascii")
            if provider == "plivo":
                await ws.send_text(
                    json.dumps(
                        {
                            "event": "playAudio",
                            "media": {
                                "contentType": "audio/x-mulaw",
                                "sampleRate": 8000,
                                "payload": payload_b64,
                            },
                        }
                    )
                )
            else:
                out_frame: dict[str, Any] = {
                    "event": "media",
                    "media": {"payload": payload_b64},
                }
                if provider in ("twilio", "exotel"):
                    out_frame["streamSid"] = stream_id
                elif provider == "telnyx":
                    out_frame["stream_id"] = stream_id
                await ws.send_text(json.dumps(out_frame))
        elif event == "media":
            media = data.get("media") or {}
            payload = media.get("payload")
            if payload:
                if provider == "plivo":
                    await ws.send_text(
                        json.dumps(
                            {
                                "event": "playAudio",
                                "media": {
                                    "contentType": "audio/x-mulaw",
                                    "sampleRate": 8000,
                                    "payload": payload,
                                },
                            }
                        )
                    )
                else:
                    echo_frame: dict[str, Any] = {
                        "event": "media",
                        "media": {"payload": payload},
                    }
                    if provider in ("twilio", "exotel"):
                        echo_frame["streamSid"] = stream_id
                    elif provider == "telnyx":
                        echo_frame["stream_id"] = stream_id
                    await ws.send_text(json.dumps(echo_frame))
        elif event == "dtmf":
            digit = (data.get("dtmf") or {}).get("digit", "")
            await ws.send_text(
                json.dumps(
                    {
                        "event": "mark",
                        "streamSid": stream_id,
                        "mark": {"name": f"dtmf-{digit}"},
                    }
                )
            )
        elif event == "stop":
            break


async def _run_pipecat_transport_pipeline(
    transport: Any,
    runner_args: RunnerArguments,
    transport_label: str,
    on_ready_cb: Any = None,
) -> None:
    """Run a Pipecat Pipeline on any Pipecat BaseTransport (AI keys or live voice loopback)."""
    from pipecat.frames.frames import (
        Frame,
        InputAudioRawFrame,
        OutputAudioRawFrame,
        OutputTransportMessageUrgentFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

    use_ai = bool(os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY"))

    if use_ai:
        pipeline = build_ai_voice_pipeline(transport, vad_analyzer=_prewarmed_vad())
    else:

        class _VoiceLoopbackProcessor(FrameProcessor):
            """Lightweight voice echo processor for live testing without paid AI API keys."""

            def __init__(self) -> None:
                super().__init__()
                self._speech_buf: bytearray = bytearray()
                self._speaking = False
                self._quiet_chunks = 0
                self._sample_rate = 16000
                self._channels = 1

            async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
                await super().process_frame(frame, direction)
                if isinstance(frame, InputAudioRawFrame):
                    self._sample_rate = frame.sample_rate or 16000
                    self._channels = frame.num_channels or 1
                    rms = _pcm16_rms(frame.audio)
                    if rms >= 280.0:
                        self._speaking = True
                        self._quiet_chunks = 0
                        self._speech_buf.extend(frame.audio)
                        if len(self._speech_buf) >= self._sample_rate * 2 * 6:
                            await self._flush_echo()
                    elif self._speaking:
                        self._speech_buf.extend(frame.audio)
                        self._quiet_chunks += 1
                        if self._quiet_chunks >= 20:
                            await self._flush_echo()
                    return
                await self.push_frame(frame, direction)

            async def _flush_echo(self) -> None:
                pcm = bytes(self._speech_buf)
                self._speech_buf.clear()
                self._speaking = False
                self._quiet_chunks = 0
                if len(pcm) < self._sample_rate // 4:
                    return
                await self.push_frame(
                    OutputAudioRawFrame(
                        audio=pcm,
                        sample_rate=self._sample_rate,
                        num_channels=self._channels,
                    )
                )

        pipeline = Pipeline([transport.input(), _VoiceLoopbackProcessor(), transport.output()])

    task = _new_pipeline_worker(pipeline, runner_args)
    session_ended = asyncio.Event()

    async def _send_chime() -> None:
        chime_pcm = b"".join(_synthesize_chime_frames(sample_rate=16000))
        await task.queue_frame(
            OutputAudioRawFrame(audio=chime_pcm, sample_rate=16000, num_channels=1)
        )

    with contextlib.suppress(Exception):

        @transport.event_handler("on_client_connected")
        async def _on_connected(_transport: Any, _client: Any = None) -> None:
            logger.info("%s client connected (session=%s)", transport_label, runner_args.session_id)
            await asyncio.sleep(0.4)
            await _send_chime()
            with contextlib.suppress(Exception):
                await task.queue_frame(
                    OutputTransportMessageUrgentFrame(
                        message={
                            "event": "agent_greeting",
                            "transport": transport_label,
                            "sessionId": runner_args.session_id,
                            "message": (
                                f"Connected via {transport_label}! Playing greeting chime. "
                                "Speak into your mic to test live voice loopback."
                            ),
                        }
                    )
                )

    with contextlib.suppress(Exception):

        @transport.event_handler("on_client_disconnected")
        async def _on_disconnected(_transport: Any, _client: Any = None) -> None:
            logger.info(
                "%s client disconnected (session=%s)", transport_label, runner_args.session_id
            )
            session_ended.set()
            await task.cancel()

    with contextlib.suppress(Exception):

        @transport.event_handler("on_app_message")
        async def _on_app_message(_transport: Any, message: Any, *_extra: Any) -> None:
            logger.info("%s app message: %s", transport_label, message)
            if isinstance(message, dict) and message.get("command") == "ping_audio":
                await _send_chime()
                with contextlib.suppress(Exception):
                    await task.queue_frame(
                        OutputTransportMessageUrgentFrame(
                            message={
                                "event": "agent_chime",
                                "transport": transport_label,
                                "message": f"Played 2-tone test chime over {transport_label}",
                            }
                        )
                    )
            else:
                with contextlib.suppress(Exception):
                    await task.queue_frame(
                        OutputTransportMessageUrgentFrame(
                            message={
                                "event": "agent_echo",
                                "transport": transport_label,
                                "sessionId": runner_args.session_id,
                                "echo": message,
                            }
                        )
                    )

    if on_ready_cb is not None:
        on_ready_cb(transport, task, session_ended)

    async def _watch_stop() -> None:
        hold = _safe_hold_seconds(runner_args.body, runner_args.idle_timeout_seconds or 300)
        cancel_t = asyncio.create_task(runner_args.cancel_event.wait())
        ended_t = asyncio.create_task(session_ended.wait())
        try:
            await asyncio.wait(
                {cancel_t, ended_t},
                timeout=hold,
                return_when=asyncio.FIRST_COMPLETED,
            )
            await task.cancel()
        finally:
            cancel_t.cancel()
            ended_t.cancel()

    watcher = asyncio.create_task(_watch_stop())
    try:
        await _run_pipeline_worker(task)
    finally:
        watcher.cancel()


async def _run_smallwebrtc_agent(args: SmallWebRTCRunnerArguments) -> None:
    """Run real Pipecat SmallWebRTCTransport over aiortc PeerConnection."""
    from pipecat.transports.base_transport import TransportParams
    from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

    transport = SmallWebRTCTransport(
        webrtc_connection=args.webrtc_connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        ),
    )
    await _run_pipecat_transport_pipeline(transport, args, "SmallWebRTC")


async def _run_daily_agent(args: DailyRunnerArguments) -> None:
    """Run Pipecat DailyTransport for Daily WebRTC rooms."""
    logger.info("Starting Daily session=%s room=%s", args.session_id, args.room_url)
    if _is_daily_room_url(args.room_url):
        try:
            from pipecat.transports.daily.transport import DailyParams, DailyTransport

            transport = DailyTransport(
                room_url=args.room_url,
                token=args.token,
                bot_name="Pipecat Agent",
                params=DailyParams(audio_in_enabled=True, audio_out_enabled=True),
            )
            await _run_pipecat_transport_pipeline(transport, args, "Daily")
            return
        except Exception:
            logger.exception(
                "DailyTransport failed for room=%s; falling back to hold",
                args.room_url,
            )

    hold = _safe_hold_seconds(args.body, 60)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(args.cancel_event.wait(), timeout=hold)


async def _run_sip_agent(args: SIPRunnerArguments) -> None:
    """Run native Pipecat SIPTransport (baresip) registering or dialing out via SIP."""
    logger.info(
        "Starting SIP session=%s uri=sip:%s@%s transport=%s dialout=%s",
        args.session_id,
        args.user,
        args.domain,
        args.transport,
        args.dialout_uri,
    )
    from pipecat.transports.sip.connection import SIPConnection
    from pipecat.transports.sip.transport import SIPParams, SIPTransport

    conn = SIPConnection(
        user=args.user,
        domain=args.domain,
        password=args.password,
        transport=args.transport,
        reg_interval=args.reg_interval,
    )
    transport = SIPTransport(
        connection=conn,
        params=SIPParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=16000,
            audio_out_sample_rate=16000,
        ),
    )

    def _wire_sip_events(tr: Any, _task: Any, _ended: asyncio.Event) -> None:
        @tr.event_handler("on_dialin_ready")
        async def _on_ready(_tr: Any, sip_uri: str) -> None:
            logger.info("SIP endpoint registered and ready: %s", sip_uri)
            if args.dialout_uri:
                logger.info("Initiating SIP dialout to %s", args.dialout_uri)
                err = await tr.start_dialout({"sipUri": args.dialout_uri})
                if err:
                    logger.warning("SIP dialout returned error: %s", err)

    await _run_pipecat_transport_pipeline(transport, args, "SIP", on_ready_cb=_wire_sip_events)


async def _run_moq_agent(args: MOQRunnerArguments) -> None:
    """Run native Pipecat MOQTransport (Media over QUIC / WebTransport)."""
    logger.info(
        "Starting MOQ session=%s relay=%s namespace=%s participant=%s peer=%s",
        args.session_id,
        args.relay_url,
        args.namespace,
        args.participant_id,
        args.peer_id,
    )
    from pipecat.transports.moq.transport import MOQParams, MOQTransport

    params = MOQParams(
        audio_in_enabled=True,
        audio_out_enabled=True,
        audio_in_sample_rate=16000,
        audio_out_sample_rate=16000,
        relay_url=args.relay_url,
        namespace=args.namespace,
        participant_id=args.participant_id,
        peer_id=args.peer_id,
        verify_ssl=args.verify_ssl,
        serve=args.serve,
    )
    transport = MOQTransport(params=params)
    await _run_pipecat_transport_pipeline(transport, args, "MOQ")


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
            if runner_args.transport_type and runner_args.transport_type != "websocket":
                await _run_telephony_websocket(runner_args)
                return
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
                    raw_text = msg["text"]
                    try:
                        parsed = json.loads(raw_text)
                        if isinstance(parsed, dict) and parsed.get("command") == "ping_audio":
                            chime = b"".join(_synthesize_chime_frames(sample_rate=16000))
                            await ws.send_bytes(chime)
                            await ws.send_text(
                                json.dumps(
                                    {
                                        "event": "agent_chime",
                                        "sampleRate": 16000,
                                        "bytes": len(chime),
                                    }
                                )
                            )
                            continue
                    except Exception:
                        pass
                    await ws.send_text(
                        json.dumps({"echo": raw_text, "sessionId": runner_args.session_id})
                    )
                elif msg.get("bytes") is not None:
                    await ws.send_bytes(msg["bytes"])

        case DailyRunnerArguments():
            await _run_daily_agent(runner_args)

        case SmallWebRTCRunnerArguments():
            await _run_smallwebrtc_agent(runner_args)

        case SIPRunnerArguments():
            await _run_sip_agent(runner_args)

        case MOQRunnerArguments():
            await _run_moq_agent(runner_args)

        case _:
            raise ValueError(f"Unsupported runner arguments: {type(runner_args)}")
