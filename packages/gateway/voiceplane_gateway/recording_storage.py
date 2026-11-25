"""External object/filesystem storage backends for call audio recordings.

Recordings are never stored as large BLOBs in the OLTP relational database: the database holds
only metadata and a ``storage_uri`` (``local://...`` or ``s3://...``), while audio bytes live
on a dedicated filesystem path / volume or S3-compatible object store and are served via
chunked byte-range streaming.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import logging
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlparse

from voiceplane_gateway.ssrf import safe_async_client

logger = logging.getLogger("voiceplane_gateway.recording_storage")

CHUNK_SIZE = 64 * 1024  # 64 KiB streaming chunks

ALLOWED_RECORDING_CONTENT_TYPES: dict[str, str] = {
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/ogg": ".ogg",
    "audio/webm": ".webm",
    "audio/mp4": ".m4a",
    "audio/flac": ".flac",
}

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def normalize_recording_content_type(raw: str | None) -> str | None:
    """Return a canonical allowlisted audio MIME type, or ``None`` if disallowed."""
    base = (raw or "audio/wav").split(";", 1)[0].strip().lower()
    if not base:
        base = "audio/wav"
    return base if base in ALLOWED_RECORDING_CONTENT_TYPES else None


def _safe_segment(value: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", value.strip()).strip("._-")
    return cleaned[:128] or fallback


@dataclass(frozen=True)
class RecordingStream:
    """Metadata and async byte iterator for a full or partial recording read."""

    total_size: int
    start: int
    end: int
    chunks: AsyncIterator[bytes]

    @property
    def content_length(self) -> int:
        return max(0, self.end - self.start + 1) if self.total_size > 0 else 0


class RecordingNotFoundError(FileNotFoundError):
    """Raised when a recording URI is missing from backing storage."""


class RecordingRangeError(ValueError):
    """Raised when a requested byte range cannot be satisfied."""

    def __init__(self, total_size: int) -> None:
        super().__init__(f"Unsatisfiable range for total size {total_size}")
        self.total_size = total_size


def parse_byte_range(range_hdr: str, total: int) -> tuple[int, int]:
    """Parse a single HTTP ``Range: bytes=...`` spec against ``total`` bytes."""
    if total <= 0:
        raise RecordingRangeError(total)
    spec_part = range_hdr.strip()[6:].split(",", 1)[0].strip()
    start_s, sep, end_s = spec_part.partition("-")
    if not sep:
        raise RecordingRangeError(total)
    try:
        if start_s == "":
            suffix = int(end_s)
            if suffix <= 0:
                raise ValueError("empty suffix")
            start = max(0, total - suffix)
            end = total - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total - 1
            end = min(end, total - 1)
    except ValueError as exc:
        raise RecordingRangeError(total) from exc
    if start < 0 or start > end or start >= total:
        raise RecordingRangeError(total)
    return start, end


class RecordingStorage(Protocol):
    async def put(
        self,
        *,
        namespace: str,
        session_id: str,
        data: bytes,
        content_type: str,
    ) -> str: ...

    async def open_stream(
        self,
        storage_uri: str,
        *,
        range_header: str | None = None,
    ) -> RecordingStream: ...

    async def delete(self, storage_uri: str) -> bool: ...

    async def close(self) -> None: ...


class LocalFilesystemRecordingStorage:
    """Store recordings as atomic files under a dedicated directory and stream byte ranges."""

    def __init__(self, root_dir: Path, *, ephemeral: bool = False) -> None:
        self.root_dir = root_dir.resolve()
        self._ephemeral = ephemeral
        self.root_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_local_uri(self, storage_uri: str) -> Path:
        if not storage_uri.startswith("local://"):
            raise RecordingNotFoundError(f"Unsupported local recording URI: {storage_uri}")
        rel = storage_uri[len("local://") :].lstrip("/")
        if not rel or ".." in Path(rel).parts:
            raise RecordingNotFoundError("Invalid recording path")
        target = (self.root_dir / rel).resolve()
        if not target.is_relative_to(self.root_dir):
            raise RecordingNotFoundError("Recording path escapes root directory")
        return target

    async def put(
        self,
        *,
        namespace: str,
        session_id: str,
        data: bytes,
        content_type: str,
    ) -> str:
        ext = ALLOWED_RECORDING_CONTENT_TYPES.get(content_type, ".wav")
        ns_seg = _safe_segment(namespace, "default")
        sid_seg = _safe_segment(session_id, "session")
        rel = f"{ns_seg}/{sid_seg}{ext}"
        target = self._resolve_local_uri(f"local://{rel}")

        def _write_atomic() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".rec-", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                os.replace(tmp_name, target)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise

        await asyncio.to_thread(_write_atomic)
        return f"local://{rel}"

    async def open_stream(
        self,
        storage_uri: str,
        *,
        range_header: str | None = None,
    ) -> RecordingStream:
        path = self._resolve_local_uri(storage_uri)

        def _stat_size() -> int:
            if not path.is_file():
                raise RecordingNotFoundError(str(path))
            return path.stat().st_size

        total = await asyncio.to_thread(_stat_size)
        if range_header and range_header.strip().lower().startswith("bytes="):
            start, end = parse_byte_range(range_header, total)
        else:
            start, end = 0, max(0, total - 1)

        async def _iter_file() -> AsyncIterator[bytes]:
            if total <= 0:
                return
            remaining = end - start + 1
            fh = await asyncio.to_thread(path.open, "rb")
            try:
                if start > 0:
                    await asyncio.to_thread(fh.seek, start)
                while remaining > 0:
                    chunk = await asyncio.to_thread(fh.read, min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
            finally:
                await asyncio.to_thread(fh.close)

        return RecordingStream(total_size=total, start=start, end=end, chunks=_iter_file())

    async def delete(self, storage_uri: str) -> bool:
        try:
            path = self._resolve_local_uri(storage_uri)
        except RecordingNotFoundError:
            return False

        def _unlink() -> bool:
            try:
                path.unlink()
                return True
            except FileNotFoundError:
                return False

        return await asyncio.to_thread(_unlink)

    async def close(self) -> None:
        if self._ephemeral:
            await asyncio.to_thread(shutil.rmtree, self.root_dir, True)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class S3RecordingStorage:
    """Minimal dependency-free S3-compatible recording store using AWS SigV4 + httpx."""

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint: str = "",
        access_key: str = "",
        secret_key: str = "",
        prefix: str = "recordings",
        allow_internal_hosts: list[str] | None = None,
    ) -> None:
        self.bucket = bucket.strip()
        self.region = (region or "us-east-1").strip()
        self.endpoint = endpoint.strip().rstrip("/")
        self.access_key = access_key.strip()
        self.secret_key = secret_key.strip()
        self.prefix = prefix.strip().strip("/")
        self._allow_hosts = allow_internal_hosts or []

    def _object_url(self, key: str) -> tuple[str, str, str]:
        encoded_key = quote(key.lstrip("/"), safe="/-_.~")
        if self.endpoint:
            base = self.endpoint
            parsed = urlparse(base)
            host = parsed.netloc
            base_path = parsed.path.rstrip("/")
            canonical_uri = f"{base_path}/{quote(self.bucket, safe='-_.~')}/{encoded_key}"
            url = f"{parsed.scheme}://{host}{canonical_uri}"
            return url, host, canonical_uri
        host = f"{self.bucket}.s3.{self.region}.amazonaws.com"
        canonical_uri = f"/{encoded_key}"
        return f"https://{host}{canonical_uri}", host, canonical_uri

    def _sign_headers(
        self,
        *,
        method: str,
        host: str,
        canonical_uri: str,
        payload_hash: str,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, str]:
        now = datetime.now(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        for k, v in (extra_headers or {}).items():
            headers[k.lower()] = v.strip()

        if not self.access_key or not self.secret_key:
            out = {k: v for k, v in headers.items() if k != "host"}
            return out

        signed_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
        signed_headers = ";".join(signed_keys)
        canonical_request = "\n".join(
            [method, canonical_uri, "", canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        k_date = _hmac_sha256(f"AWS4{self.secret_key}".encode(), date_stamp)
        k_region = _hmac_sha256(k_date, self.region)
        k_service = _hmac_sha256(k_region, "s3")
        k_signing = _hmac_sha256(k_service, "aws4_request")
        sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        out = {k: v for k, v in headers.items() if k != "host"}
        out["Authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}"
        )
        return out

    def _parse_s3_uri(self, storage_uri: str) -> str:
        prefix = f"s3://{self.bucket}/"
        if not storage_uri.startswith(prefix):
            raise RecordingNotFoundError(f"Recording URI does not match bucket: {storage_uri}")
        return storage_uri[len(prefix) :]

    async def put(
        self,
        *,
        namespace: str,
        session_id: str,
        data: bytes,
        content_type: str,
    ) -> str:
        ext = ALLOWED_RECORDING_CONTENT_TYPES.get(content_type, ".wav")
        ns_seg = _safe_segment(namespace, "default")
        sid_seg = _safe_segment(session_id, "session")
        rel = f"{ns_seg}/{sid_seg}{ext}"
        key = f"{self.prefix}/{rel}" if self.prefix else rel
        url, host, canonical_uri = self._object_url(key)
        payload_hash = await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
        headers = self._sign_headers(
            method="PUT",
            host=host,
            canonical_uri=canonical_uri,
            payload_hash=payload_hash,
            extra_headers={"content-type": content_type},
        )
        async with safe_async_client(self._allow_hosts, timeout=30.0) as client:
            resp = await client.put(url, content=data, headers=headers)
            resp.raise_for_status()
        return f"s3://{self.bucket}/{key}"

    async def open_stream(
        self,
        storage_uri: str,
        *,
        range_header: str | None = None,
    ) -> RecordingStream:
        key = self._parse_s3_uri(storage_uri)
        url, host, canonical_uri = self._object_url(key)
        empty_hash = hashlib.sha256(b"").hexdigest()

        head_headers = self._sign_headers(
            method="HEAD", host=host, canonical_uri=canonical_uri, payload_hash=empty_hash
        )
        async with safe_async_client(self._allow_hosts, timeout=15.0) as client:
            head_resp = await client.head(url, headers=head_headers)
            if head_resp.status_code == 404:
                raise RecordingNotFoundError(storage_uri)
            head_resp.raise_for_status()
            total = int(head_resp.headers.get("content-length") or "0")

        if range_header and range_header.strip().lower().startswith("bytes="):
            start, end = parse_byte_range(range_header, total)
            extra = {"range": f"bytes={start}-{end}"}
        else:
            start, end = 0, max(0, total - 1)
            extra = {}

        get_headers = self._sign_headers(
            method="GET",
            host=host,
            canonical_uri=canonical_uri,
            payload_hash=empty_hash,
            extra_headers=extra,
        )

        async def _iter_s3() -> AsyncIterator[bytes]:
            if total <= 0:
                return
            async with (
                safe_async_client(self._allow_hosts, timeout=30.0) as client,
                client.stream("GET", url, headers=get_headers) as resp,
            ):
                if resp.status_code == 404:
                    raise RecordingNotFoundError(storage_uri)
                resp.raise_for_status()
                async for chunk in resp.aiter_bytes(CHUNK_SIZE):
                    yield chunk

        return RecordingStream(total_size=total, start=start, end=end, chunks=_iter_s3())

    async def delete(self, storage_uri: str) -> bool:
        try:
            key = self._parse_s3_uri(storage_uri)
        except RecordingNotFoundError:
            return False
        url, host, canonical_uri = self._object_url(key)
        empty_hash = hashlib.sha256(b"").hexdigest()
        headers = self._sign_headers(
            method="DELETE", host=host, canonical_uri=canonical_uri, payload_hash=empty_hash
        )
        async with safe_async_client(self._allow_hosts, timeout=15.0) as client:
            resp = await client.delete(url, headers=headers)
            if resp.status_code == 404:
                return False
            resp.raise_for_status()
            return True

    async def close(self) -> None:
        return None


def _default_recordings_dir(database_url: str) -> tuple[Path, bool]:
    """Derive a sensible default recordings directory (ephemeral temp dir for :memory: tests)."""
    if ":memory:" in database_url:
        tmp = Path(tempfile.mkdtemp(prefix="voiceplane-recordings-"))
        return tmp, True
    if database_url.startswith("sqlite"):
        # sqlite+aiosqlite:////data/voiceplane.db -> /data/recordings
        raw_path = database_url.split(":///", 1)[-1]
        if raw_path and raw_path != ":memory:":
            return Path(raw_path).resolve().parent / "recordings", False
    return Path("/data/recordings"), False


def build_recording_storage(settings: object) -> RecordingStorage:
    """Instantiate the configured recording backend (filesystem or S3)."""
    backend = str(getattr(settings, "recording_storage_backend", "filesystem") or "filesystem")
    if backend == "s3":
        bucket = str(getattr(settings, "recording_s3_bucket", "") or "").strip()
        if not bucket:
            raise RuntimeError(
                "VOICEPLANE_RECORDING_S3_BUCKET is required when "
                "VOICEPLANE_RECORDING_STORAGE_BACKEND=s3"
            )
        allow_hosts = (
            settings.parsed_allowed_internal_hosts()
            if hasattr(settings, "parsed_allowed_internal_hosts")
            else []
        )
        return S3RecordingStorage(
            bucket=bucket,
            region=str(getattr(settings, "recording_s3_region", "us-east-1") or "us-east-1"),
            endpoint=str(getattr(settings, "recording_s3_endpoint", "") or ""),
            access_key=str(getattr(settings, "recording_s3_access_key", "") or ""),
            secret_key=str(getattr(settings, "recording_s3_secret_key", "") or ""),
            prefix=str(getattr(settings, "recording_s3_prefix", "recordings") or "recordings"),
            allow_internal_hosts=allow_hosts,
        )

    explicit_dir = str(getattr(settings, "recording_storage_dir", "") or "").strip()
    if explicit_dir:
        return LocalFilesystemRecordingStorage(Path(explicit_dir), ephemeral=False)
    default_dir, ephemeral = _default_recordings_dir(str(getattr(settings, "database_url", "")))
    return LocalFilesystemRecordingStorage(default_dir, ephemeral=ephemeral)
