"""Pipecat-native RunnerArguments subclasses for strict isinstance() compatibility."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from pipecat.runner.types import (
    CallData,
)
from pipecat.runner.types import (
    DailyRunnerArguments as PipecatDailyRunnerArguments,
)
from pipecat.runner.types import (
    LiveKitRunnerArguments as PipecatLiveKitRunnerArguments,
)
from pipecat.runner.types import (
    MOQRunnerArguments as PipecatMOQRunnerArguments,
)
from pipecat.runner.types import (
    RunnerArguments as PipecatRunnerArguments,
)
from pipecat.runner.types import (
    SIPRunnerArguments as PipecatSIPRunnerArguments,
)
from pipecat.runner.types import (
    SmallWebRTCRunnerArguments as PipecatSmallWebRTCRunnerArguments,
)
from pipecat.runner.types import (
    WebSocketRunnerArguments as PipecatWebSocketRunnerArguments,
)


@dataclass
class _K8sSessionMixin:
    """Kubernetes runner extensions mixed into native Pipecat runner argument classes."""

    idle_timeout_seconds: int = field(default=300, kw_only=True)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, kw_only=True)
    timeline: Any = field(default=None, kw_only=True)

    def _apply_k8s_defaults(self) -> None:
        self.handle_sigint = False
        self.handle_sigterm = False
        self.pipeline_idle_timeout_secs = float(self.idle_timeout_seconds)

    def create_timeline_observer(
        self,
        *,
        capture_transcripts: bool | None = None,
        capture_tool_payloads: bool | None = None,
    ) -> Any:
        """Create a Pipecat BaseObserver wired to this session's Call Session Viewer timeline.

        Transcript text and tool payloads are captured only when the agent opts in through
        ``spec.observability.captureTranscripts`` / ``captureToolPayloads``. Passing ``True``
        here does not override that: the gateway redacts content the agent did not opt into.
        """
        from pipecat_k8s_runner.timeline import SessionTimelineCollector, SessionTimelineObserver

        collector = self.timeline
        if collector is None:
            collector = SessionTimelineCollector(
                session_id=str(getattr(self, "session_id", "") or "local"),
                pod_name="local-runner",
            )
            self.timeline = collector
        return SessionTimelineObserver(
            collector,
            capture_transcripts=capture_transcripts,
            capture_tool_payloads=capture_tool_payloads,
        )


@dataclass
class RunnerArguments(PipecatRunnerArguments, _K8sSessionMixin):
    """Base K8s runner arguments inheriting directly from `pipecat.runner.types.RunnerArguments`."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


@dataclass
class LiveKitRunnerArguments(PipecatLiveKitRunnerArguments, _K8sSessionMixin):
    """LiveKit runner arguments inheriting from `pipecat.runner.types.LiveKitRunnerArguments`."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


@dataclass
class DailyRunnerArguments(PipecatDailyRunnerArguments, _K8sSessionMixin):
    """Daily runner arguments inheriting from `pipecat.runner.types.DailyRunnerArguments`."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


@dataclass
class WebSocketRunnerArguments(PipecatWebSocketRunnerArguments, _K8sSessionMixin):
    """WebSocket arguments inheriting from `pipecat.runner.types.WebSocketRunnerArguments`."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


@dataclass
class SmallWebRTCRunnerArguments(PipecatSmallWebRTCRunnerArguments, _K8sSessionMixin):
    """SmallWebRTC arguments inheriting from `pipecat.runner.types.SmallWebRTCRunnerArguments`."""

    webrtc_connection: Any = None
    offer_sdp: str = field(default="", kw_only=True)
    offer_type: str = field(default="offer", kw_only=True)
    ice_servers: list[dict[str, Any]] = field(default_factory=list, kw_only=True)
    answer_future: asyncio.Future[dict[str, Any]] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()

    def set_answer(self, sdp: str, sdp_type: str = "answer") -> None:
        if self.answer_future and not self.answer_future.done():
            self.answer_future.set_result({"sdp": sdp, "type": sdp_type})


@dataclass
class SIPRunnerArguments(PipecatSIPRunnerArguments, _K8sSessionMixin):
    """SIP runner arguments inheriting from `pipecat.runner.types.SIPRunnerArguments`."""

    dialout_uri: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


@dataclass
class MOQRunnerArguments(PipecatMOQRunnerArguments, _K8sSessionMixin):
    """MOQ runner arguments inheriting from `pipecat.runner.types.MOQRunnerArguments`."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


__all__ = [
    "CallData",
    "RunnerArguments",
    "LiveKitRunnerArguments",
    "DailyRunnerArguments",
    "WebSocketRunnerArguments",
    "SmallWebRTCRunnerArguments",
    "SIPRunnerArguments",
    "MOQRunnerArguments",
]
