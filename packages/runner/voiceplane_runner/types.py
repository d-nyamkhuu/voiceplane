"""Pipecat-native RunnerArguments subclasses, auto-observer hooks, and transport helpers."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
from collections.abc import Callable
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

_logger = logging.getLogger("voiceplane_runner.types")

_CURRENT_RUNNER_ARGS: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "voiceplane_current_runner_args", default=None
)

_EXTENDED_TELEPHONY_PROVIDERS: frozenset[str] = frozenset({"vonage", "jambonz", "genesys"})


def get_current_runner_args() -> Any:
    """Return the active session's ``RunnerArguments`` inside a running bot task, if any."""
    return _CURRENT_RUNNER_ARGS.get()


def set_current_runner_args(runner_args: Any) -> contextvars.Token[Any]:
    """Bind ``runner_args`` to the current async execution context."""
    return _CURRENT_RUNNER_ARGS.set(runner_args)


def reset_current_runner_args(token: contextvars.Token[Any]) -> None:
    """Restore previous ``_CURRENT_RUNNER_ARGS`` ContextVar value."""
    _CURRENT_RUNNER_ARGS.reset(token)


@dataclass
class _K8sSessionMixin:
    """Kubernetes runner extensions mixed into native Pipecat runner argument classes."""

    agent_name: str = field(default="", kw_only=True)
    pod_name: str = field(default="", kw_only=True)
    idle_timeout_seconds: int = field(default=300, kw_only=True)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, kw_only=True)
    timeline: Any = field(default=None, kw_only=True)
    on_dtmf: Callable[[str], Any] | None = field(default=None, kw_only=True)
    on_transfer: Callable[[str, str, dict[str, str]], Any] | None = field(
        default=None, kw_only=True
    )

    def _apply_k8s_defaults(self) -> None:
        self.handle_sigint = False
        self.handle_sigterm = False
        self.pipeline_idle_timeout_secs = float(self.idle_timeout_seconds)
        self._dtmf_callbacks: list[Callable[[str], Any]] = []
        self._transfer_callbacks: list[Callable[[str, str, dict[str, str]], Any]] = []
        self._pipeline_task: Any = None
        self._transport: Any = None

    def register_dtmf_handler(self, callback: Callable[[str], Any]) -> Callable[[str], Any]:
        """Register an async or sync callback invoked when ``POST /dtmf`` dispatches digits."""
        if not hasattr(self, "_dtmf_callbacks"):
            self._dtmf_callbacks = []
        self._dtmf_callbacks.append(callback)
        return callback

    def register_transfer_handler(
        self, callback: Callable[[str, str, dict[str, str]], Any]
    ) -> Callable[[str, str, dict[str, str]], Any]:
        """Register a sync or async callback invoked when ``POST /transfer`` triggers a transfer."""
        if not hasattr(self, "_transfer_callbacks"):
            self._transfer_callbacks = []
        self._transfer_callbacks.append(callback)
        return callback

    def register_transport(self, transport: Any) -> Any:
        """Bind a transport instance (e.g. ``SIPTransport``) for runner-level call control."""
        self._transport = transport
        return transport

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
        from voiceplane_runner.timeline import SessionTimelineCollector, SessionTimelineObserver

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
    offer_type: str = field(default="offer", kw_only=True)
    ice_servers: list[dict[str, Any]] = field(default_factory=list, kw_only=True)

    def __post_init__(self) -> None:
        super().__post_init__()
        self._apply_k8s_defaults()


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


def _build_extended_telephony_transport(
    runner_args: PipecatWebSocketRunnerArguments,
    transport_params: dict[str, Callable[[], Any]] | None,
    provider: str,
) -> Any:
    """Build FastAPIWebsocketTransport for Vonage, Jambonz, and Genesys AudioHook carriers."""
    from pipecat.transports.websocket.fastapi import (
        FastAPIWebsocketParams,
        FastAPIWebsocketTransport,
    )

    params: Any = None
    if transport_params:
        for key in (provider, "websocket", "twilio"):
            factory = transport_params.get(key)
            if callable(factory):
                params = factory()
                break

    if params is None:
        params = FastAPIWebsocketParams(audio_in_enabled=True, audio_out_enabled=True)
    elif not isinstance(params, FastAPIWebsocketParams):
        raw_fields = params.model_dump() if hasattr(params, "model_dump") else {}
        valid_fields = set(FastAPIWebsocketParams.model_fields.keys())
        filtered = {k: v for k, v in raw_fields.items() if k in valid_fields}
        params = FastAPIWebsocketParams(**filtered)

    params.add_wav_header = False

    if params.serializer is None:
        if provider == "vonage":
            from pipecat.serializers.vonage import VonageFrameSerializer

            params.serializer = VonageFrameSerializer()
        elif provider == "jambonz":
            from pipecat.serializers.jambonz import JambonzFrameSerializer

            params.serializer = JambonzFrameSerializer()
        elif provider == "genesys":
            from pipecat.serializers.genesys import GenesysAudioHookSerializer

            params.serializer = GenesysAudioHookSerializer()

    return FastAPIWebsocketTransport(websocket=runner_args.websocket, params=params)


def install_pipecat_hooks() -> None:
    """Idempotently wrap ``PipelineTask``/``PipelineWorker`` and ``create_transport``."""

    def _patch_init(cls: Any) -> None:
        orig_init = cls.__init__
        if getattr(orig_init, "_voiceplane_patched", False):
            return
        import inspect

        try:
            sig = inspect.signature(orig_init)
        except (TypeError, ValueError):
            sig = None

        @functools.wraps(orig_init)
        def _wrapped_init(self: Any, pipeline: Any, *args: Any, **kwargs: Any) -> None:
            active_args = _CURRENT_RUNNER_ARGS.get()
            if active_args is not None and hasattr(active_args, "create_timeline_observer"):
                active_args._pipeline_task = self
                from voiceplane_runner.timeline import SessionTimelineObserver

                if sig is not None:
                    try:
                        bound = sig.bind_partial(self, pipeline, *args, **kwargs)
                        raw_observers = bound.arguments.get("observers")
                        obs_list = list(raw_observers) if raw_observers is not None else []
                        if not any(isinstance(obs, SessionTimelineObserver) for obs in obs_list):
                            obs_list.append(active_args.create_timeline_observer())
                            bound.arguments["observers"] = obs_list
                        orig_init(*bound.args, **bound.kwargs)
                        return
                    except TypeError:
                        pass

                raw_observers = kwargs.get("observers")
                obs_list = list(raw_observers) if raw_observers is not None else []
                if not any(isinstance(obs, SessionTimelineObserver) for obs in obs_list):
                    obs_list.append(active_args.create_timeline_observer())
                    kwargs["observers"] = obs_list
            orig_init(self, pipeline, *args, **kwargs)

        _wrapped_init._voiceplane_patched = True  # type: ignore[attr-defined]
        cls.__init__ = _wrapped_init

    # 1. Auto-attach SessionTimelineObserver onto PipelineWorker (and its deprecated
    #    PipelineTask alias, removed in pipecat 2.0) inside sessions. A missing PipelineWorker
    #    means an incompatible pipecat: say so loudly instead of silently losing timelines.
    try:
        from pipecat.pipeline.worker import PipelineWorker

        _patch_init(PipelineWorker)
    except ImportError:
        _logger.warning(
            "pipecat.pipeline.worker.PipelineWorker not found; the session timeline observer "
            "will NOT be attached automatically (unsupported pipecat version?)"
        )

    with contextlib.suppress(ImportError):
        from pipecat.pipeline.task import PipelineTask

        _patch_init(PipelineTask)

    # 2. Extend pipecat.runner.utils.create_transport with Vonage, Jambonz, and Genesys support
    try:
        import pipecat.runner.utils as runner_utils

        orig_create_transport = runner_utils.create_transport
        if not getattr(orig_create_transport, "_voiceplane_patched", False):

            @functools.wraps(orig_create_transport)
            async def _wrapped_create_transport(
                runner_args: Any, transport_params: dict[str, Callable[[], Any]]
            ) -> Any:
                provider = str(getattr(runner_args, "transport_type", "") or "").lower()
                if (
                    isinstance(runner_args, PipecatWebSocketRunnerArguments)
                    and provider in _EXTENDED_TELEPHONY_PROVIDERS
                ):
                    transport = _build_extended_telephony_transport(
                        runner_args, transport_params, provider
                    )
                else:
                    transport = await orig_create_transport(runner_args, transport_params)
                active_args = _CURRENT_RUNNER_ARGS.get()
                if active_args is not None:
                    active_args._transport = transport
                if hasattr(runner_args, "_transport"):
                    runner_args._transport = transport
                return transport

            _wrapped_create_transport._voiceplane_patched = True  # type: ignore[attr-defined]
            runner_utils.create_transport = _wrapped_create_transport
    except (ImportError, AttributeError):
        _logger.warning(
            "pipecat.runner.utils.create_transport not found; Vonage/Jambonz/Genesys "
            "transports are unavailable through create_transport (unsupported pipecat version?)"
        )

    # 3. Record directly constructed SIPTransport instances so signed POST /transfer can
    #    invoke Pipecat's native sip_refer() / sip_attended_transfer() automatically.
    with contextlib.suppress(ImportError, AttributeError):
        from pipecat.transports.sip.transport import SIPTransport

        orig_sip_init = SIPTransport.__init__
        if not getattr(orig_sip_init, "_voiceplane_patched", False):

            @functools.wraps(orig_sip_init)
            def _wrapped_sip_init(self: Any, *args: Any, **kwargs: Any) -> None:
                orig_sip_init(self, *args, **kwargs)
                active_args = _CURRENT_RUNNER_ARGS.get()
                if active_args is not None:
                    active_args._transport = self

            _wrapped_sip_init._voiceplane_patched = True  # type: ignore[attr-defined]
            SIPTransport.__init__ = _wrapped_sip_init  # type: ignore[method-assign]


def _default_transport_params() -> dict[str, Callable[[], Any]]:
    """Build sensible default parameter factories across all supported Voiceplane transports."""
    from pipecat.transports.base_transport import TransportParams
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams

    def _ws_params() -> Any:
        return FastAPIWebsocketParams(audio_in_enabled=True, audio_out_enabled=True)

    def _base_params() -> Any:
        return TransportParams(audio_in_enabled=True, audio_out_enabled=True)

    def _daily_params() -> Any:
        from pipecat.transports.daily.transport import DailyParams

        return DailyParams(audio_in_enabled=True, audio_out_enabled=True)

    def _livekit_params() -> Any:
        from pipecat.transports.livekit.transport import LiveKitParams

        return LiveKitParams(audio_in_enabled=True, audio_out_enabled=True)

    def _sip_params() -> Any:
        from pipecat.transports.sip.transport import SIPParams

        return SIPParams(audio_in_enabled=True, audio_out_enabled=True)

    def _moq_params() -> Any:
        from pipecat.transports.moq.transport import MOQParams

        return MOQParams(audio_in_enabled=True, audio_out_enabled=True)

    return {
        "daily": _daily_params,
        "webrtc": _base_params,
        "livekit": _livekit_params,
        "websocket": _ws_params,
        "twilio": _ws_params,
        "telnyx": _ws_params,
        "plivo": _ws_params,
        "exotel": _ws_params,
        "vonage": _ws_params,
        "jambonz": _ws_params,
        "genesys": _ws_params,
        "sip": _sip_params,
        "moq": _moq_params,
    }


async def create_voiceplane_transport(
    runner_args: Any,
    transport_params: dict[str, Callable[[], Any]] | None = None,
) -> Any:
    """Create a Pipecat transport for any Voiceplane transport or 7-carrier telephony stream."""
    install_pipecat_hooks()
    import pipecat.runner.utils as runner_utils

    merged = _default_transport_params()
    if transport_params:
        merged.update(transport_params)
    return await runner_utils.create_transport(runner_args, merged)


install_pipecat_hooks()

__all__ = [
    "CallData",
    "RunnerArguments",
    "LiveKitRunnerArguments",
    "DailyRunnerArguments",
    "WebSocketRunnerArguments",
    "SmallWebRTCRunnerArguments",
    "SIPRunnerArguments",
    "MOQRunnerArguments",
    "create_voiceplane_transport",
    "get_current_runner_args",
    "install_pipecat_hooks",
    "reset_current_runner_args",
    "set_current_runner_args",
]
