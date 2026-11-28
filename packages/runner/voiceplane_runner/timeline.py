"""Pipecat BaseObserver & batched reporter for Call Session Timeline inspection.

Captures timestamped conversational turns, speech/VAD spans, transcriptions, LLM responses,
function/tool calls (arguments, results, durations, errors), user barge-in interruptions,
DTMF keypad events, optional 16kHz WAV call audio, per-stage latency & token metrics,
and pipeline errors without blocking real-time audio.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from pipecat.frames import frames as _pf
from pipecat.metrics import metrics as _pm
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transports.base_output import BaseOutputTransport
from pydantic import ValidationError
from voiceplane_common.auth import sign_internal_request
from voiceplane_common.models import SessionEventInput, SessionEventsBatchRequest

from voiceplane_runner.recording import SessionAudioRecorder, derive_recording_url

logger = logging.getLogger("voiceplane_runner.timeline")

MAX_BUFFERED_EVENTS = 2000


def _frame_classes(*names: str, module: Any = _pf) -> tuple[type, ...]:
    """Resolve pipecat classes by name, skipping any the installed version doesn't define.

    Frames are matched with ``isinstance`` so transport-specific subclasses count too: LiveKit
    and Daily emit ``UserAudioRawFrame`` (an ``InputAudioRawFrame``), speech-to-speech services
    emit ``SpeechOutputAudioRawFrame`` (an ``OutputAudioRawFrame``).
    """
    return tuple(cls for name in names if isinstance(cls := getattr(module, name, None), type))


_INPUT_AUDIO = _frame_classes("InputAudioRawFrame")
_OUTPUT_AUDIO = _frame_classes("OutputAudioRawFrame")
_USER_STARTED = _frame_classes("UserStartedSpeakingFrame")
_USER_STOPPED = _frame_classes("UserStoppedSpeakingFrame")
_TRANSCRIPTION = _frame_classes("TranscriptionFrame")
_INPUT_DTMF = _frame_classes("InputDTMFFrame")
_OUTPUT_DTMF = _frame_classes("OutputDTMFFrame", "OutputDTMFUrgentFrame")
_LLM_START = _frame_classes("LLMFullResponseStartFrame")
_LLM_TEXT = _frame_classes("LLMTextFrame")
_LLM_END = _frame_classes("LLMFullResponseEndFrame")
_BOT_STARTED = _frame_classes("BotStartedSpeakingFrame")
_BOT_STOPPED = _frame_classes("BotStoppedSpeakingFrame")
_INTERRUPTION = _frame_classes("InterruptionFrame", "StartInterruptionFrame")
_FN_IN_PROGRESS = _frame_classes("FunctionCallInProgressFrame")
_FN_RESULT = _frame_classes("FunctionCallResultFrame")
_FN_CANCEL = _frame_classes("FunctionCallCancelFrame")
_METRICS = _frame_classes("MetricsFrame")
_ERROR = _frame_classes("ErrorFrame")
_TTFB_METRIC = _frame_classes("TTFBMetricsData", module=_pm)
_LLM_USAGE_METRIC = _frame_classes("LLMUsageMetricsData", module=_pm)
_TTS_USAGE_METRIC = _frame_classes("TTSUsageMetricsData", module=_pm)


_MAX_EVENT_PAYLOAD_BYTES = 16000
_MAX_EVENT_PAYLOAD_KEYS = 64


def _safe_json_value(
    value: Any,
    *,
    max_str: int = 2048,
    max_items: int = 32,
    max_depth: int = 6,
) -> Any:
    """Convert arbitrary tool arguments/results into bounded JSON-serializable values."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…[truncated]"
    if max_depth <= 0:
        try:
            rendered = json.dumps(value, default=str)
        except Exception:
            rendered = repr(value)
        return rendered if len(rendered) <= max_str else rendered[:max_str] + "…[truncated]"
    if isinstance(value, dict):
        return {
            str(k): _safe_json_value(
                v, max_str=max_str, max_items=max_items, max_depth=max_depth - 1
            )
            for _, (k, v) in zip(range(max_items), value.items(), strict=False)
        }
    if isinstance(value, (list, tuple)):
        return [
            _safe_json_value(v, max_str=max_str, max_items=max_items, max_depth=max_depth - 1)
            for v in value[:max_items]
        ]
    try:
        rendered = json.dumps(value, default=str)
        return rendered if len(rendered) <= max_str else rendered[:max_str] + "…[truncated]"
    except Exception:
        return repr(value)[:max_str]


def _payload_size(value: Any) -> int:
    return len(json.dumps(value, default=str))


def _bound_event_payload(
    raw_payload: dict[str, Any] | None,
    *,
    max_bytes: int = _MAX_EVENT_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Bound an event payload to SessionEventInput's <=16 KiB / <=64-key contract (L-12)."""
    if not raw_payload:
        return {}
    sanitized = _safe_json_value(raw_payload)
    if not isinstance(sanitized, dict):
        return {}
    if len(sanitized) <= _MAX_EVENT_PAYLOAD_KEYS and _payload_size(sanitized) <= max_bytes:
        return sanitized

    # Step 1: progressively tighten string/item/depth limits so metadata keys stay intact.
    for max_str, max_items, max_depth in ((512, 16, 4), (128, 8, 3), (64, 4, 2)):
        compact = _safe_json_value(
            raw_payload, max_str=max_str, max_items=max_items, max_depth=max_depth
        )
        if not isinstance(compact, dict):
            return {"_truncated": True}
        if len(compact) > _MAX_EVENT_PAYLOAD_KEYS - 1:
            compact = dict(list(compact.items())[: _MAX_EVENT_PAYLOAD_KEYS - 1])
        compact["_truncated"] = True
        if _payload_size(compact) <= max_bytes:
            return compact

    # Step 2: shrink the largest top-level values until within max_bytes.
    out: dict[str, Any] = {}
    for k, v in list(sanitized.items())[: _MAX_EVENT_PAYLOAD_KEYS - 1]:
        out[k[:128]] = v
    out["_truncated"] = True
    by_size = sorted(
        (k for k in out if k != "_truncated"),
        key=lambda k: _payload_size(out[k]),
        reverse=True,
    )
    for k in by_size:
        if _payload_size(out) <= max_bytes:
            return out
        try:
            rendered = json.dumps(out[k], default=str)
        except Exception:
            rendered = repr(out[k])
        out[k] = rendered[:256] + "...[truncated]"
    if _payload_size(out) <= max_bytes:
        return out

    # Step 3: hard backstop — keep smallest keys that fit alongside _truncated=True.
    minimal: dict[str, Any] = {"_truncated": True}
    for k, v in sorted(out.items(), key=lambda kv: _payload_size(kv[1])):
        if k == "_truncated" or len(minimal) >= _MAX_EVENT_PAYLOAD_KEYS:
            continue
        candidate = {**minimal, k: v}
        if _payload_size(candidate) <= max_bytes:
            minimal = candidate
    return minimal


def _classify_stage(processor_name: str) -> str:
    low = processor_name.lower()
    if any(k in low for k in ("stt", "transcrib", "deepgramstt", "whisper", "assemblyai")):
        return "stt"
    if any(k in low for k in ("tts", "elevenlabs", "cartesia", "deepgramtts", "polly", "playht")):
        return "tts"
    if any(k in low for k in ("llm", "openai", "anthropic", "gemini", "groq", "ollama", "bedrock")):
        return "llm"
    return "pipeline"


def _extract_dtmf_digits(frame: Any) -> list[str]:
    """Extract string digit(s) from Pipecat InputDTMFFrame / OutputDTMFFrame."""
    digits: list[str] = []
    buttons = getattr(frame, "buttons", None)
    if buttons:
        for item in buttons:
            if item is None:
                continue
            val = getattr(item, "value", item)
            if val is not None and str(val):
                digits.append(str(val))
        if digits:
            return digits
    button = getattr(frame, "button", None)
    if button is not None:
        val = getattr(button, "value", button)
        if val is not None and str(val):
            digits.append(str(val))
            return digits
    raw_digit = getattr(frame, "digit", None)
    if raw_digit is not None and str(raw_digit):
        digits.append(str(raw_digit))
    return digits


def derive_events_url(gateway_callback_url: str | None) -> str | None:
    if not gateway_callback_url:
        return None
    if gateway_callback_url.endswith("/complete"):
        return gateway_callback_url[: -len("/complete")] + "/events"
    return gateway_callback_url.rstrip("/") + "/events"


async def post_signed_callback(
    url: str,
    raw_body: bytes,
    *,
    callback_token: str | None,
    callback_key: str,
    content_type: str = "application/json",
    client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    """POST a payload to a gateway callback URL with the session token and v2 HMAC signature.

    The signature covers ``raw_body`` and the URL path. Exceptions propagate to the caller.
    """
    headers = {"Content-Type": content_type}
    if callback_token:
        headers["X-Voiceplane-Callback-Token"] = callback_token
    if callback_key:
        path = urlparse(url).path
        headers.update(sign_internal_request(callback_key, raw_body, method="POST", path=path))
    if client is not None:
        return await client.post(url, content=raw_body, headers=headers)
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as temp_client:
        return await temp_client.post(url, content=raw_body, headers=headers)


class SessionTimelineCollector:
    """Buffers timeline events for one session and ships signed batches to the gateway."""

    def __init__(
        self,
        *,
        session_id: str,
        pod_name: str,
        events_url: str | None = None,
        callback_token: str | None = None,
        callback_key: str = "",
        flush_interval_seconds: float = 2.0,
        max_batch_size: int = 40,
        capture_transcripts: bool = False,
        capture_tool_payloads: bool = False,
        record_audio: bool = False,
    ) -> None:
        self.session_id = session_id
        # What the agent opted into (spec.observability); the gateway redacts anything else.
        self.capture_transcripts = capture_transcripts
        self.capture_tool_payloads = capture_tool_payloads
        self.record_audio = record_audio
        self.audio_recorder: SessionAudioRecorder | None = (
            SessionAudioRecorder() if record_audio else None
        )
        self.pod_name = pod_name
        self.events_url = events_url
        self.callback_token = callback_token
        self.callback_key = callback_key
        self.flush_interval_seconds = flush_interval_seconds
        self.max_batch_size = max_batch_size

        self.started_monotonic = time.monotonic()
        self._seq = 0
        self._buffer: list[SessionEventInput] = []
        self._all_events: list[SessionEventInput] = []
        self._flush_lock = asyncio.Lock()
        self._flush_needed = asyncio.Event()
        self._flush_task: asyncio.Task[Any] | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._closed = False

        # Aggregate session metrics returned on completion callback
        self._llm_ttfbs: list[float] = []
        self._tts_ttfas: list[float] = []
        self.total_llm_tokens = 0
        self.total_tts_chars = 0

    def offset_ms(self) -> int:
        return max(0, int((time.monotonic() - self.started_monotonic) * 1000))

    @property
    def recorded_events(self) -> list[SessionEventInput]:
        return list(self._all_events)

    def summary_metrics(self) -> dict[str, Any]:
        metrics: dict[str, Any] = {}
        if self._llm_ttfbs:
            metrics["ttfbMs"] = round(sum(self._llm_ttfbs) / len(self._llm_ttfbs), 1)
        if self._tts_ttfas:
            metrics["ttfaMs"] = round(sum(self._tts_ttfas) / len(self._tts_ttfas), 1)
        if self.total_llm_tokens:
            metrics["llmTokens"] = self.total_llm_tokens
        if self.total_tts_chars:
            metrics["ttsChars"] = self.total_tts_chars
        return metrics

    def start(self) -> None:
        if self.events_url and self._flush_task is None:
            self._flush_task = asyncio.create_task(
                self._periodic_flush(), name=f"timeline-{self.session_id[:8]}"
            )

    def record(
        self,
        *,
        category: str,
        event_type: str,
        title: str,
        actor: str = "system",
        text: str | None = None,
        status: str = "ok",
        offset_ms: int | None = None,
        duration_ms: int | None = None,
        turn_index: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> SessionEventInput:
        self._seq += 1
        bounded_payload = _bound_event_payload(payload)
        safe_offset = self.offset_ms() if offset_ms is None else max(0, offset_ms)
        safe_duration = max(0, min(duration_ms, 86_400_000)) if duration_ms is not None else None
        safe_turn = max(0, min(turn_index, 100_000)) if turn_index is not None else None
        safe_title = (title or event_type or "event")[:256]
        safe_text = text[:8192] if isinstance(text, str) else None
        try:
            ev = SessionEventInput(
                seq=self._seq,
                timestamp=datetime.now(UTC),
                offsetMs=min(safe_offset, 86_400_000),
                durationMs=safe_duration,
                turnIndex=safe_turn,
                category=category,  # type: ignore[arg-type]
                eventType=event_type[:64],
                actor=actor,  # type: ignore[arg-type]
                title=safe_title,
                text=safe_text,
                status=status,  # type: ignore[arg-type]
                payload=bounded_payload,
            )
        except ValidationError:
            logger.warning(
                "Timeline event %s failed validation for session %s; recording minimal fallback",
                event_type,
                self.session_id,
                exc_info=True,
            )
            ev = SessionEventInput(
                seq=self._seq,
                timestamp=datetime.now(UTC),
                offsetMs=min(safe_offset, 86_400_000),
                durationMs=safe_duration,
                turnIndex=safe_turn,
                category="lifecycle",
                eventType=(event_type or "event")[:64],
                actor="system",
                title=safe_title,
                text=safe_text,
                status="error" if status == "error" else "ok",
                payload={"_truncated": True},
            )
        self._buffer.append(ev)
        if len(self._buffer) > MAX_BUFFERED_EVENTS:
            del self._buffer[: len(self._buffer) - MAX_BUFFERED_EVENTS]
        self._all_events.append(ev)
        if len(self._all_events) > MAX_BUFFERED_EVENTS:
            del self._all_events[: len(self._all_events) - MAX_BUFFERED_EVENTS]
        if len(self._buffer) >= self.max_batch_size and self.events_url:
            self._flush_needed.set()
        return ev

    async def _periodic_flush(self) -> None:
        try:
            while not self._closed:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._flush_needed.wait(), timeout=self.flush_interval_seconds
                    )
                self._flush_needed.clear()
                while self._buffer and not self._closed:
                    before = len(self._buffer)
                    sent = await self.flush()
                    if sent == 0 and len(self._buffer) >= before:
                        break
        except asyncio.CancelledError:
            pass

    def _drop_flushed_through(self, batch: list[SessionEventInput]) -> None:
        if not batch:
            return
        last_seq = batch[-1].seq
        if last_seq is not None:
            self._buffer = [ev for ev in self._buffer if ev.seq is None or ev.seq > last_seq]
        else:
            del self._buffer[: len(batch)]

    async def flush(self) -> int:
        async with self._flush_lock:
            if not self._buffer or not self.events_url:
                return 0
            batch = list(self._buffer[: self.max_batch_size])
            payload = SessionEventsBatchRequest(podName=self.pod_name, events=batch)
            raw_body = payload.model_dump_json().encode("utf-8")
            if self._http_client is None:
                self._http_client = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
            try:
                resp = await post_signed_callback(
                    self.events_url,
                    raw_body,
                    callback_token=self.callback_token,
                    callback_key=self.callback_key,
                    client=self._http_client,
                )
                if 200 <= resp.status_code < 300:
                    self._drop_flushed_through(batch)
                    return len(batch)
                if resp.status_code in (400, 409, 422):
                    logger.debug(
                        "Gateway permanently rejected timeline batch for %s (%s); dropping batch",
                        self.session_id,
                        resp.status_code,
                    )
                    self._drop_flushed_through(batch)
                    return 0
                logger.debug(
                    "Gateway temporarily rejected timeline batch for %s (%s); retaining in buffer",
                    self.session_id,
                    resp.status_code,
                )
                return 0
            except Exception:
                logger.debug(
                    "Failed flushing timeline batch for %s; retaining in buffer",
                    self.session_id,
                    exc_info=True,
                )
                return 0

    async def close(self) -> None:
        self._closed = True
        self._flush_needed.set()
        if self._flush_task is not None:
            # Let a flush that is already on the wire finish: cancelling it after the gateway
            # stored the batch (but before we dropped it from the buffer) would send it twice.
            # The loop exits on _closed; the wait outlasts the HTTP client's own timeout.
            task, self._flush_task = self._flush_task, None
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=15.0)
            except TimeoutError:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            except asyncio.CancelledError:
                task.cancel()
                raise
        try:
            while self._buffer and self.events_url:
                before_len = len(self._buffer)
                sent = await self.flush()
                if sent == 0 and len(self._buffer) >= before_len:
                    break
        finally:
            if self._http_client is not None:
                await self._http_client.aclose()
                self._http_client = None


class SessionTimelineObserver(BaseObserver):
    """Pipecat BaseObserver capturing turns, transcripts, tool calls, DTMF, audio, and latencies."""

    def __init__(
        self,
        collector: SessionTimelineCollector,
        *,
        capture_transcripts: bool | None = None,
        capture_tool_payloads: bool | None = None,
    ) -> None:
        super().__init__()
        self.collector = collector
        # Defaults follow the agent's opt-in carried by the collector (off unless enabled).
        self.capture_transcripts = (
            collector.capture_transcripts if capture_transcripts is None else capture_transcripts
        )
        self.capture_tool_payloads = (
            collector.capture_tool_payloads
            if capture_tool_payloads is None
            else capture_tool_payloads
        )

        self._seen_frame_ids: dict[int, None] = {}
        self._turn_index = 0
        self._user_speaking_start_ms: int | None = None
        self._bot_speaking_start_ms: int | None = None
        self._llm_response_start_ms: int | None = None
        self._llm_chunks: list[str] = []
        self._llm_chars = 0
        self._active_tools: dict[str, tuple[int, str, Any]] = {}

    async def on_push_frame(self, data: FramePushed) -> None:
        frame = data.frame
        if getattr(data, "first_push", True) is False:
            return
        # H-9: Pipecat 1.17 broadcasts speaking, interruption, and function-call frames as two
        # distinct instances (DOWNSTREAM + UPSTREAM) linked by broadcast_sibling_id. Skip the
        # non-downstream copy and record sibling IDs so synthetic mocks omitting direction are
        # deduplicated too.
        sibling_id = getattr(frame, "broadcast_sibling_id", None)
        direction = getattr(data, "direction", None)
        if (
            sibling_id is not None
            and direction is not None
            and direction != FrameDirection.DOWNSTREAM
        ):
            return
        frame_id = getattr(frame, "id", None)
        if isinstance(frame_id, int):
            if frame_id in self._seen_frame_ids:
                return
            self._seen_frame_ids[frame_id] = None
            if isinstance(sibling_id, int):
                self._seen_frame_ids[sibling_id] = None
            while len(self._seen_frame_ids) > 10000:
                self._seen_frame_ids.pop(next(iter(self._seen_frame_ids)))

        now_ms = self.collector.offset_ms()

        # 0. Opt-in transport-agnostic raw PCM audio capture (16kHz 16-bit mono WAV).
        # Input audio (incl. UserAudioRawFrame) is the user track. Output audio (TTS, speech-to-
        # speech, mixed/silence) is the bot track, but only as pushed by the output transport:
        # it re-chunks every TTS frame into new frames after playing them, so counting the
        # producer's frame as well would record the bot twice (and include audio that an
        # interruption discarded before it was heard).
        is_input_audio = isinstance(frame, _INPUT_AUDIO)
        if is_input_audio or isinstance(frame, _OUTPUT_AUDIO):
            if not is_input_audio and not isinstance(data.source, BaseOutputTransport):
                return
            recorder = self.collector.audio_recorder
            if self.collector.record_audio and recorder is not None:
                raw_audio = getattr(frame, "audio", None)
                if isinstance(raw_audio, (bytes, bytearray)) and raw_audio:
                    sr = int(getattr(frame, "sample_rate", 16000) or 16000)
                    ch = int(getattr(frame, "num_channels", 1) or 1)
                    track = "user" if is_input_audio else "bot"
                    raw_bytes = bytes(raw_audio)
                    if sr != recorder.sample_rate or ch != 1:
                        await asyncio.to_thread(
                            recorder.append_frame,
                            raw_bytes,
                            sample_rate=sr,
                            num_channels=ch,
                            track=track,
                            offset_ms=now_ms,
                        )
                    else:
                        recorder.append_frame(
                            raw_bytes,
                            sample_rate=sr,
                            num_channels=ch,
                            track=track,
                            offset_ms=now_ms,
                        )
            return

        source_name = getattr(data.source, "name", None) or type(data.source).__name__

        # 1. User speech boundaries (starts a new turn)
        if isinstance(frame, _USER_STARTED):
            self._turn_index += 1
            self._user_speaking_start_ms = now_ms
            return

        if isinstance(frame, _USER_STOPPED):
            start = self._user_speaking_start_ms
            self._user_speaking_start_ms = None
            dur = max(0, now_ms - start) if start is not None else None
            self.collector.record(
                category="speech",
                event_type="user.speaking",
                actor="user",
                title="User spoke",
                offset_ms=start if start is not None else now_ms,
                duration_ms=dur,
                turn_index=self._turn_index or 1,
            )
            return

        # 2. Final STT transcript
        if isinstance(frame, _TRANSCRIPTION):
            text = (getattr(frame, "text", "") or "").strip()
            if not text:
                return
            if self._turn_index == 0:
                self._turn_index = 1
            self.collector.record(
                category="transcript",
                event_type="user.transcript",
                actor="user",
                title="User transcript",
                text=text if self.capture_transcripts else "[redacted]",
                offset_ms=now_ms,
                turn_index=self._turn_index,
                payload={"userId": getattr(frame, "user_id", "") or ""},
            )
            return

        # 3. DTMF keypad input/output
        is_user_dtmf = isinstance(frame, _INPUT_DTMF)
        if is_user_dtmf or isinstance(frame, _OUTPUT_DTMF):
            if getattr(frame, "_voiceplane_dtmf_recorded", False):
                return
            is_user = is_user_dtmf
            for digit in _extract_dtmf_digits(frame):
                self.collector.record(
                    category="dtmf",
                    event_type="user.dtmf" if is_user else "bot.dtmf",
                    actor="user" if is_user else "bot",
                    title=f"DTMF keypad: {digit}",
                    offset_ms=now_ms,
                    turn_index=self._turn_index or 1,
                    payload={"digit": digit},
                )
            return

        # 4. LLM streaming response buffering -> single clean response span
        if isinstance(frame, _LLM_START):
            self._llm_response_start_ms = now_ms
            self._llm_chunks = []
            self._llm_chars = 0
            return

        if isinstance(frame, _LLM_TEXT):
            chunk = getattr(frame, "text", "") or ""
            if chunk and self._llm_chars < 65536:
                remaining = 65536 - self._llm_chars
                piece = chunk[:remaining]
                self._llm_chunks.append(piece)
                self._llm_chars += len(piece)
            return

        if isinstance(frame, _LLM_END):
            full_text = "".join(self._llm_chunks).strip()
            start = self._llm_response_start_ms
            self._llm_response_start_ms = None
            self._llm_chunks = []
            self._llm_chars = 0
            if full_text:
                dur = max(0, now_ms - start) if start is not None else None
                self.collector.record(
                    category="llm",
                    event_type="llm.response",
                    actor="bot",
                    title="Assistant response",
                    text=full_text if self.capture_transcripts else "[redacted]",
                    offset_ms=start if start is not None else now_ms,
                    duration_ms=dur,
                    turn_index=self._turn_index or 1,
                    payload={"processor": source_name},
                )
            return

        # 5. Bot audio output boundaries
        if isinstance(frame, _BOT_STARTED):
            self._bot_speaking_start_ms = now_ms
            return

        if isinstance(frame, _BOT_STOPPED):
            start = self._bot_speaking_start_ms
            self._bot_speaking_start_ms = None
            dur = max(0, now_ms - start) if start is not None else None
            self.collector.record(
                category="speech",
                event_type="bot.speaking",
                actor="bot",
                title="Assistant spoke",
                offset_ms=start if start is not None else now_ms,
                duration_ms=dur,
                turn_index=self._turn_index or 1,
            )
            return

        # 6. Barge-in / interruption
        if isinstance(frame, _INTERRUPTION):
            self.collector.record(
                category="interruption",
                event_type="user.interruption",
                actor="user",
                title="User interrupted assistant (barge-in)",
                offset_ms=now_ms,
                turn_index=self._turn_index or 1,
            )
            return

        # 7. Tool / Function Calls (Start -> Result / Error / Cancel)
        if isinstance(frame, _FN_IN_PROGRESS):
            fn_name = str(getattr(frame, "function_name", "unknown_tool"))
            call_id = str(getattr(frame, "tool_call_id", f"call-{now_ms}"))
            raw_args = getattr(frame, "arguments", None)
            safe_args = _safe_json_value(raw_args) if self.capture_tool_payloads else "[redacted]"
            if len(self._active_tools) >= 512:
                self._active_tools.pop(next(iter(self._active_tools)))
            self._active_tools[call_id] = (now_ms, fn_name, safe_args)
            self.collector.record(
                category="tool",
                event_type="tool.started",
                actor="tool",
                title=f"Tool called: {fn_name}",
                status="in_progress",
                offset_ms=now_ms,
                turn_index=self._turn_index or 1,
                payload={
                    "toolName": fn_name,
                    "toolCallId": call_id,
                    "arguments": safe_args,
                },
            )
            return

        if isinstance(frame, _FN_RESULT):
            fn_name = str(getattr(frame, "function_name", "unknown_tool"))
            call_id = str(getattr(frame, "tool_call_id", f"call-{now_ms}"))
            started_info = self._active_tools.pop(call_id, None)
            start_ms = started_info[0] if started_info else now_ms
            dur = max(0, now_ms - start_ms)
            raw_args = getattr(frame, "arguments", None)
            safe_args = (
                started_info[2]
                if started_info is not None
                else (_safe_json_value(raw_args) if self.capture_tool_payloads else "[redacted]")
            )
            raw_res = getattr(frame, "result", None)
            safe_res = _safe_json_value(raw_res) if self.capture_tool_payloads else "[redacted]"
            err = getattr(frame, "error", None)
            is_err = bool(err)
            self.collector.record(
                category="tool",
                event_type="tool.error" if is_err else "tool.completed",
                actor="tool",
                title=f"Tool {'failed' if is_err else 'completed'}: {fn_name}",
                text=str(err) if is_err else None,
                status="error" if is_err else "ok",
                offset_ms=start_ms,
                duration_ms=dur,
                turn_index=self._turn_index or 1,
                payload={
                    "toolName": fn_name,
                    "toolCallId": call_id,
                    "arguments": safe_args,
                    "result": safe_res,
                    "error": str(err) if is_err else None,
                },
            )
            return

        if isinstance(frame, _FN_CANCEL):
            fn_name = str(getattr(frame, "function_name", "unknown_tool"))
            call_id = str(getattr(frame, "tool_call_id", f"call-{now_ms}"))
            started_info = self._active_tools.pop(call_id, None)
            start_ms = started_info[0] if started_info else now_ms
            self.collector.record(
                category="tool",
                event_type="tool.cancelled",
                actor="tool",
                title=f"Tool cancelled: {fn_name}",
                status="cancelled",
                offset_ms=start_ms,
                duration_ms=max(0, now_ms - start_ms),
                turn_index=self._turn_index or 1,
                payload={"toolName": fn_name, "toolCallId": call_id},
            )
            return

        # 8. Latency & Token/Character Metrics
        if isinstance(frame, _METRICS):
            for item in getattr(frame, "data", None) or []:
                proc = str(getattr(item, "processor", None) or source_name)
                stage = _classify_stage(proc)
                if isinstance(item, _TTFB_METRIC):
                    val_ms = round(float(getattr(item, "value", 0.0)) * 1000.0, 1)
                    if stage == "llm":
                        self.collector._llm_ttfbs.append(val_ms)
                    elif stage == "tts":
                        self.collector._tts_ttfas.append(val_ms)
                    self.collector.record(
                        category="metric",
                        event_type="metric.ttfb",
                        actor="system",
                        title=f"{proc} TTFB: {val_ms}ms",
                        offset_ms=now_ms,
                        duration_ms=int(val_ms),
                        turn_index=self._turn_index or 1,
                        payload={"processor": proc, "stage": stage, "ttfbMs": val_ms},
                    )
                elif isinstance(item, _LLM_USAGE_METRIC):
                    val = getattr(item, "value", None)
                    prompt_toks = int(getattr(val, "prompt_tokens", 0) or 0)
                    comp_toks = int(getattr(val, "completion_tokens", 0) or 0)
                    self.collector.total_llm_tokens += prompt_toks + comp_toks
                    self.collector.record(
                        category="metric",
                        event_type="metric.usage",
                        actor="system",
                        title=f"{proc} tokens: {prompt_toks} in / {comp_toks} out",
                        offset_ms=now_ms,
                        turn_index=self._turn_index or 1,
                        payload={
                            "processor": proc,
                            "stage": "llm",
                            "promptTokens": prompt_toks,
                            "completionTokens": comp_toks,
                        },
                    )
                elif isinstance(item, _TTS_USAGE_METRIC):
                    chars = int(getattr(item, "value", 0) or 0)
                    self.collector.total_tts_chars += chars
                    self.collector.record(
                        category="metric",
                        event_type="metric.usage",
                        actor="system",
                        title=f"{proc} TTS chars: {chars}",
                        offset_ms=now_ms,
                        turn_index=self._turn_index or 1,
                        payload={"processor": proc, "stage": "tts", "ttsChars": chars},
                    )
            return

        # 9. Pipeline Errors
        if isinstance(frame, _ERROR):
            err_msg = str(getattr(frame, "error", "Pipeline error"))
            fatal = bool(getattr(frame, "fatal", False))
            proc_obj = getattr(frame, "processor", None)
            proc_name = getattr(proc_obj, "name", None) or source_name
            self.collector.record(
                category="error",
                event_type="pipeline.error",
                actor="system",
                title=f"Pipeline error ({proc_name})",
                text=err_msg,
                status="error",
                offset_ms=now_ms,
                turn_index=self._turn_index or 1,
                payload={"processor": proc_name, "fatal": fatal},
            )


__all__ = [
    "MAX_BUFFERED_EVENTS",
    "SessionTimelineCollector",
    "SessionTimelineObserver",
    "derive_events_url",
    "derive_recording_url",
    "post_signed_callback",
]
