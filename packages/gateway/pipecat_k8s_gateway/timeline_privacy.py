"""Privacy controls for call-session timelines (review C1).

Voice transcripts and tool arguments routinely carry personal, health, payment or credential
data. The gateway is the enforcement point because the runner executes tenant code:

- Capture is opt-in per agent (``spec.observability.captureTranscripts`` /
  ``captureToolPayloads``, both off by default). Text the agent did not opt into is redacted at
  ingest, whatever the runner sends.
- Roles below ``operator`` see timelines with transcript text and tool payloads redacted.
- Stored events are purged after ``session_event_retention_days``.
"""

from __future__ import annotations

from typing import Any

from pipecat_k8s_common.constants import ROLE_LEVEL
from pipecat_k8s_common.models import SessionEventInput, SessionTimelineResponse

REDACTED = "[redacted]"
TRANSCRIPT_CATEGORIES = frozenset({"transcript", "llm"})
_TOOL_PAYLOAD_KEYS = ("arguments", "result")

# Session metadata keys recording what the agent opted into when the session started.
META_CAPTURE_TRANSCRIPTS = "captureTranscripts"
META_CAPTURE_TOOL_PAYLOADS = "captureToolPayloads"


def _redact_tool_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: (REDACTED if k in _TOOL_PAYLOAD_KEYS else v) for k, v in payload.items()}


def redact_ingested_events(
    events: list[SessionEventInput], *, transcripts: bool, tool_payloads: bool
) -> list[SessionEventInput]:
    """Drop the text the agent did not opt into before it is stored."""
    out: list[SessionEventInput] = []
    for ev in events:
        update: dict[str, Any] = {}
        if not transcripts and ev.category in TRANSCRIPT_CATEGORIES and ev.text:
            update["text"] = REDACTED
        if not tool_payloads and ev.category == "tool" and ev.payload:
            update["payload"] = _redact_tool_payload(ev.payload)
        out.append(ev.model_copy(update=update) if update else ev)
    return out


def can_read_call_content(role: str) -> bool:
    return ROLE_LEVEL.get(role, 0) >= ROLE_LEVEL["operator"]


def redact_timeline_for_viewer(timeline: SessionTimelineResponse) -> SessionTimelineResponse:
    """Timeline without transcript text or tool payloads, for roles below ``operator``."""
    events = []
    for ev in timeline.events:
        update: dict[str, Any] = {}
        if ev.category in TRANSCRIPT_CATEGORIES and ev.text:
            update["text"] = REDACTED
        if ev.category == "tool" and ev.payload:
            update["payload"] = _redact_tool_payload(ev.payload)
        events.append(ev.model_copy(update=update) if update else ev)
    turns = [
        t.model_copy(
            update={
                "userText": REDACTED if t.userText else t.userText,
                "botText": REDACTED if t.botText else t.botText,
            }
        )
        for t in timeline.turns
    ]
    return timeline.model_copy(update={"events": events, "turns": turns})
