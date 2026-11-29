"""Graceful drain for gateway pods, run as the container's preStop hook.

``python -m voiceplane_gateway.drain`` marks the pod as draining (``/readyz`` then returns 503,
so the Service stops sending new requests), waits for endpoint removal to propagate, then
waits until no proxied WebSocket calls remain or ``VOICEPLANE_SHUTDOWN_DRAIN_SECONDS`` passes.

This matters because uvicorn closes every open WebSocket (code 1012) as soon as it gets
SIGTERM: without the drain, every proxied call on a pod drops a few seconds into a rollout.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import urllib.request
from pathlib import Path

DRAIN_FILE = Path(os.environ.get("VOICEPLANE_DRAIN_FILE", "/tmp/voiceplane-gateway-draining"))
_ENDPOINT_PROPAGATION_SECONDS = 5.0


def is_draining() -> bool:
    return DRAIN_FILE.exists()


def mark_draining() -> None:
    DRAIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    DRAIN_FILE.touch()


def clear_draining() -> None:
    """Remove any leftover drain marker from a previous container run (H-4)."""
    with contextlib.suppress(OSError):
        DRAIN_FILE.unlink(missing_ok=True)


def _active_websockets(url: str) -> int | None:
    try:
        with urllib.request.urlopen(url, timeout=2) as resp:  # noqa: S310 - fixed loopback URL
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # 503 while draining still carries the body
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:
            return None
    except Exception:
        return None
    value = body.get("activeWebsockets") if isinstance(body, dict) else None
    return int(value) if isinstance(value, int) else None


def drain(*, budget_seconds: float, url: str, poll_seconds: float = 1.0) -> int:
    """Mark draining and wait; returns the number of WebSockets still open at the end."""
    mark_draining()
    started = time.monotonic()
    time.sleep(min(_ENDPOINT_PROPAGATION_SECONDS, max(budget_seconds, 0.0)))
    remaining = _active_websockets(url)
    last_known: int | None = remaining
    # Treat None as "unknown" (transient probe timeout/error) and keep waiting until the
    # drain budget expires rather than aborting preStop early and dropping live calls (H-5).
    while (remaining is None or remaining > 0) and time.monotonic() - started < budget_seconds:
        time.sleep(poll_seconds)
        remaining = _active_websockets(url)
        if remaining is not None:
            last_known = remaining
    if remaining is not None:
        return remaining
    return last_known if last_known is not None else 0


def main() -> None:
    budget = float(os.environ.get("VOICEPLANE_SHUTDOWN_DRAIN_SECONDS", "0") or 0)
    port = os.environ.get("VOICEPLANE_PORT", "8000")
    url = os.environ.get("VOICEPLANE_DRAIN_URL", f"http://127.0.0.1:{port}/readyz")
    left = drain(budget_seconds=max(budget, _ENDPOINT_PROPAGATION_SECONDS), url=url)
    print(f"voiceplane drain: {left} proxied WebSocket(s) still open", flush=True)


if __name__ == "__main__":
    main()
