"""Closing a session's timeline never resends a batch that is already on the wire.

UI e2e finding: ``close()`` used to cancel the periodic flush mid-request. The gateway had
stored the batch, the runner had not yet dropped it from its buffer, and the final flush sent
it again, so every event showed twice in the Call Session Viewer.
"""

from __future__ import annotations

import asyncio
import json

import httpx
from voiceplane_runner.timeline import SessionTimelineCollector


class _SlowGateway:
    """Stores every batch it receives, answering only after a delay."""

    def __init__(self) -> None:
        self.received: list[list[str]] = []
        self.in_flight = asyncio.Event()

    async def post(self, url: str, content: bytes, headers: dict[str, str]) -> httpx.Response:
        self.in_flight.set()
        titles = [e["title"] for e in json.loads(content)["events"]]
        self.received.append(titles)  # committed server-side before the reply arrives
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"accepted": len(titles)})

    async def aclose(self) -> None:
        return None


async def test_close_waits_for_the_flush_in_flight_instead_of_resending_it() -> None:
    gateway = _SlowGateway()
    collector = SessionTimelineCollector(
        session_id="s1",
        pod_name="p",
        events_url="http://gateway/internal/sessions/s1/events",
        flush_interval_seconds=0.01,
    )
    collector._http_client = gateway  # type: ignore[assignment]
    collector.start()
    collector.record(category="transcript", event_type="bot.transcript", title="Greeting")

    await asyncio.wait_for(gateway.in_flight.wait(), timeout=2)
    collector.record(category="lifecycle", event_type="t", title="Late")
    await collector.close()

    sent = [title for batch in gateway.received for title in batch]
    assert sent.count("Greeting") == 1
    assert sent.count("Late") == 1
