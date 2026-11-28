"""Transport-agnostic 16kHz 16-bit mono WAV call audio recorder for Pipecat pipelines."""

from __future__ import annotations

import io
import sys
import threading
import wave
from array import array
from typing import Literal

TARGET_SAMPLE_RATE = 16000
MAX_RECORDING_PCM_BYTES = 20 * 1024 * 1024  # 20 MiB (~10.9 minutes at 16kHz 16-bit mono)


def derive_recording_url(gateway_callback_url: str | None) -> str | None:
    """Derive ``POST /internal/sessions/{id}/recording`` from the completion callback URL."""
    if not gateway_callback_url:
        return None
    if gateway_callback_url.endswith("/complete"):
        return gateway_callback_url[: -len("/complete")] + "/recording"
    return gateway_callback_url.rstrip("/") + "/recording"


def resample_pcm16_to_mono_16k(
    raw_pcm: bytes,
    *,
    sample_rate: int,
    num_channels: int = 1,
) -> bytes:
    """Convert raw 16-bit signed LE PCM of arbitrary rate/channels to 16kHz 16-bit mono LE PCM."""
    even_len = len(raw_pcm) - (len(raw_pcm) % 2)
    if even_len <= 0:
        return b""
    if sample_rate <= 0:
        sample_rate = TARGET_SAMPLE_RATE
    if num_channels <= 0:
        num_channels = 1

    if sample_rate == TARGET_SAMPLE_RATE and num_channels == 1:
        return raw_pcm[:even_len]

    samples = array("h")
    samples.frombytes(raw_pcm[:even_len])
    if sys.byteorder != "little":
        samples.byteswap()

    # 1. Downmix multi-channel frames to mono by averaging channels per sample frame.
    if num_channels > 1:
        frame_count = len(samples) // num_channels
        if frame_count <= 0:
            return b""
        mono = array("h", [0]) * frame_count
        if num_channels == 2:
            for i in range(frame_count):
                idx = i * 2
                mono[i] = (samples[idx] + samples[idx + 1]) // 2
        else:
            for i in range(frame_count):
                base = i * num_channels
                acc = 0
                for ch in range(num_channels):
                    acc += samples[base + ch]
                mono[i] = acc // num_channels
        samples = mono

    n_in = len(samples)
    if n_in == 0:
        return b""

    if sample_rate == TARGET_SAMPLE_RATE:
        if sys.byteorder != "little":
            out_le = array("h", samples)
            out_le.byteswap()
            return out_le.tobytes()
        return samples.tobytes()

    # 2. Resample mono int16 samples to 16kHz using linear interpolation.
    n_out = max(1, int(round(n_in * TARGET_SAMPLE_RATE / sample_rate)))
    out = array("h", [0]) * n_out
    if n_in == 1:
        out[0] = samples[0]
    elif sample_rate == 8000 and n_out == n_in * 2:
        # Fast exact 2x upsample for 8kHz telephony audio.
        last = n_in - 1
        for i in range(last):
            s0 = samples[i]
            s1 = samples[i + 1]
            j = i * 2
            out[j] = s0
            out[j + 1] = (s0 + s1) // 2
        out[last * 2] = samples[last]
        out[last * 2 + 1] = samples[last]
    else:
        ratio = sample_rate / TARGET_SAMPLE_RATE
        max_idx = n_in - 1
        for i in range(n_out):
            pos = i * ratio
            idx = int(pos)
            if idx >= max_idx:
                out[i] = samples[max_idx]
            else:
                frac = pos - idx
                val = int(samples[idx] * (1.0 - frac) + samples[idx + 1] * frac)
                if val > 32767:
                    val = 32767
                elif val < -32768:
                    val = -32768
                out[i] = val

    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class SessionAudioRecorder:
    """Captures user and bot PCM frames into a bounded 16kHz 16-bit mono RIFF WAV buffer."""

    def __init__(
        self,
        *,
        sample_rate: int = TARGET_SAMPLE_RATE,
        max_pcm_bytes: int = MAX_RECORDING_PCM_BYTES,
    ) -> None:
        self.sample_rate = sample_rate
        # Keep max_pcm_bytes aligned to 2-byte int16 sample boundaries.
        self.max_pcm_bytes = max(2, max_pcm_bytes - (max_pcm_bytes % 2))
        self._max_samples = self.max_pcm_bytes // 2
        self._lock = threading.Lock()
        self._pcm = bytearray()
        self._user_cursor_samples = 0
        self._bot_cursor_samples = 0
        self._frames_captured = 0
        self.truncated = False

    @property
    def has_audio(self) -> bool:
        with self._lock:
            return self._frames_captured > 0 and len(self._pcm) > 0

    @property
    def size_bytes(self) -> int:
        with self._lock:
            return len(self._pcm)

    @property
    def duration_ms(self) -> int:
        with self._lock:
            total_samples = len(self._pcm) // 2
        return int(total_samples * 1000 / self.sample_rate)

    def clear(self) -> None:
        """Release buffered PCM audio safely across worker and event-loop threads (M-19)."""
        with self._lock:
            self._pcm.clear()
            self._user_cursor_samples = 0
            self._bot_cursor_samples = 0
            self._frames_captured = 0
            self.truncated = False

    def append_frame(
        self,
        raw_pcm: bytes,
        *,
        sample_rate: int = TARGET_SAMPLE_RATE,
        num_channels: int = 1,
        track: Literal["user", "bot"] = "user",
        offset_ms: int | None = None,
    ) -> int:
        """Resample and mix/append a raw 16-bit PCM frame onto the session timeline."""
        if not raw_pcm:
            return 0
        mono_16k = resample_pcm16_to_mono_16k(
            raw_pcm, sample_rate=sample_rate, num_channels=num_channels
        )
        if not mono_16k:
            return 0

        chunk_samples = len(mono_16k) // 2
        if chunk_samples <= 0:
            return 0

        with self._lock:
            cursor = self._user_cursor_samples if track == "user" else self._bot_cursor_samples
            if offset_ms is not None and offset_ms > 0:
                offset_samples = int(offset_ms * self.sample_rate // 1000)
                # Jump forward on silence gaps (>100ms), while keeping burst chunks contiguous.
                gap_threshold = self.sample_rate // 10
                start_sample = offset_samples if offset_samples > cursor + gap_threshold else cursor
            else:
                start_sample = cursor

            if start_sample >= self._max_samples:
                self.truncated = True
                return 0

            if start_sample + chunk_samples > self._max_samples:
                chunk_samples = self._max_samples - start_sample
                mono_16k = mono_16k[: chunk_samples * 2]
                self.truncated = True

            start_byte = start_sample * 2
            end_byte = start_byte + len(mono_16k)
            cur_len = len(self._pcm)

            if start_byte >= cur_len:
                if start_byte > cur_len:
                    self._pcm.extend(b"\x00" * (start_byte - cur_len))
                self._pcm.extend(mono_16k)
            else:
                # Mix overlapping slice with saturated 16-bit addition, then append any tail.
                overlap_end = min(cur_len, end_byte)
                overlap_bytes = overlap_end - start_byte
                existing = array("h")
                existing.frombytes(self._pcm[start_byte:overlap_end])
                incoming = array("h")
                incoming.frombytes(mono_16k[:overlap_bytes])
                if sys.byteorder != "little":
                    existing.byteswap()
                    incoming.byteswap()
                for i in range(len(existing)):
                    mixed = existing[i] + incoming[i]
                    if mixed > 32767:
                        mixed = 32767
                    elif mixed < -32768:
                        mixed = -32768
                    existing[i] = mixed
                if sys.byteorder != "little":
                    existing.byteswap()
                self._pcm[start_byte:overlap_end] = existing.tobytes()
                if end_byte > cur_len:
                    self._pcm.extend(mono_16k[overlap_bytes:])

            new_cursor = start_sample + chunk_samples
            if track == "user":
                self._user_cursor_samples = new_cursor
            else:
                self._bot_cursor_samples = new_cursor
            self._frames_captured += 1
            return chunk_samples

    def to_wav_bytes(self) -> bytes:
        """Serialize the recorded 16kHz 16-bit mono PCM buffer into RIFF WAVE bytes."""
        with self._lock:
            pcm_copy = bytes(self._pcm)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(pcm_copy)
        return buf.getvalue()
