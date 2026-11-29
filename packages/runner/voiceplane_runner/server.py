"""FastAPI runner server for pod pre-warming, activation, WS handoff, DTMF, and graceful drain."""

from __future__ import annotations

import asyncio
import hmac
import importlib
import inspect
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from voiceplane_common.auth import verify_internal_request
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.models import (
    ActivatePodRequest,
    SessionCompletionRequest,
    SessionDtmfRequest,
    SessionTransferRequest,
)

from voiceplane_runner.recording import derive_recording_url
from voiceplane_runner.timeline import (
    SessionTimelineCollector,
    derive_events_url,
    post_signed_callback,
)
from voiceplane_runner.types import (
    CallData,
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    MOQRunnerArguments,
    RunnerArguments,
    SIPRunnerArguments,
    SmallWebRTCRunnerArguments,
    WebSocketRunnerArguments,
    install_pipecat_hooks,
    reset_current_runner_args,
    set_current_runner_args,
)

logger = logging.getLogger("voiceplane_runner")

BotFunc = Callable[[RunnerArguments], Awaitable[Any]]
PrewarmFunc = Callable[[], Awaitable[Any] | Any]

_COMPLETE_RETRY_BACKOFFS: tuple[float, ...] = (0.2, 0.6, 1.5)
_RECORDING_RETRY_BACKOFFS: tuple[float, ...] = (0.2, 0.6)

# SessionCompletionRequest.exitReason is capped at 1024 characters; stay safely under it.
_MAX_EXIT_REASON_CHARS = 1000
# Deadlines for the post-session I/O, which runs in its own task (see _finish_session).
_TIMELINE_CLOSE_TIMEOUT_SECONDS = 20.0
_RECORDING_UPLOAD_TIMEOUT_SECONDS = 30.0
_COMPLETE_CALLBACK_TIMEOUT_SECONDS = 45.0
_SESSION_CLEANUP_TIMEOUT_SECONDS = (
    _TIMELINE_CLOSE_TIMEOUT_SECONDS
    + _RECORDING_UPLOAD_TIMEOUT_SECONDS
    + _COMPLETE_CALLBACK_TIMEOUT_SECONDS
    + 5.0
)
# /stop: how long the bot gets to exit on its own before its task is cancelled, and how long
# /stop then waits for the cleanup. The gateway's /stop client gives up after 10 s.
_STOP_GRACE_WS_SECONDS = 0.5
_STOP_GRACE_SECONDS = 5.0
_STOP_CLEANUP_WAIT_SECONDS = 2.0


def _truncate_exit_reason(reason: str | None) -> str | None:
    if reason is None or len(reason) <= _MAX_EXIT_REASON_CHARS:
        return reason
    return reason[: _MAX_EXIT_REASON_CHARS - 1] + "…"


async def _wait_event(event: asyncio.Event, timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for ``event``; return whether it is set."""
    if event.is_set():
        return True
    with suppress(TimeoutError):
        await asyncio.wait_for(event.wait(), timeout=timeout)
    return event.is_set()


def load_bot_entrypoint(target: str) -> tuple[BotFunc, PrewarmFunc | None, Any]:
    """Load `module:func` entrypoint, optional `prewarm` hook, and optional `register_routes`."""
    install_pipecat_hooks()
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)
    module_name, _, func_name = target.partition(":")
    func_name = func_name or "bot"
    mod = importlib.import_module(module_name)
    bot_fn = getattr(mod, func_name)
    prewarm_fn = getattr(mod, "prewarm", None)
    register_routes_fn = getattr(mod, "register_routes", None)
    return bot_fn, prewarm_fn, register_routes_fn


class AgentRunner:
    """Manages a single Pipecat agent pod's warm -> active -> drain lifecycle."""

    def __init__(
        self,
        bot_fn: BotFunc,
        prewarm_fn: PrewarmFunc | None = None,
        pod_name: str | None = None,
        reuse_policy: ReusePolicy | str = ReusePolicy.NEVER,
        auto_exit_on_complete: bool = True,
        dev_mode: bool = False,
    ) -> None:
        install_pipecat_hooks()
        self.bot_fn = bot_fn
        self.prewarm_fn = prewarm_fn
        self.pod_name = pod_name or os.getenv("POD_NAME", "local-runner")
        # C1: only keys derived for THIS pod, one per direction. The cluster master secret
        # never reaches tenant code.
        self.command_key = os.getenv("VOICEPLANE_RUNNER_COMMAND_KEY", "")
        self.callback_key = os.getenv("VOICEPLANE_RUNNER_CALLBACK_KEY", "")
        self.reuse_policy = (
            ReusePolicy(reuse_policy) if isinstance(reuse_policy, str) else reuse_policy
        )
        self.auto_exit_on_complete = auto_exit_on_complete
        self.dev_mode = dev_mode

        self.state: PodState = PodState.PENDING
        self.prewarmed: bool = False
        self.draining: bool = False
        self.started_at: float = time.time()

        self._lock = asyncio.Lock()
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._active_request: ActivatePodRequest | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._active_ws: WebSocket | None = None
        self._active_runner_args: RunnerArguments | None = None
        self._connect_watchdog_task: asyncio.Task[Any] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._force_stop: bool = False
        self._ws_connected = asyncio.Event()
        self._offer_received = asyncio.Event()
        self._active_session_done = asyncio.Event()
        self._active_session_done.set()
        # Set once the session's bot coroutine has returned/raised (its cleanup may still run).
        self._bot_exited = asyncio.Event()
        self._bot_exited.set()
        # Post-session cleanup tasks (timeline flush, recording, completion callback). Held
        # here so they aren't garbage-collected, and so begin_drain can wait for them.
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._smallwebrtc_handler: Any = None
        self._smallwebrtc_pc_id: str | None = None
        self._dtmf_history: list[str] = []
        self._last_timeline: SessionTimelineCollector | None = None
        self._last_recording_wav: bytes | None = None

    @property
    def current_or_last_timeline(self) -> SessionTimelineCollector | None:
        if self._active_runner_args is not None and self._active_runner_args.timeline is not None:
            return self._active_runner_args.timeline
        return self._last_timeline

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    def _cancel_connect_watchdog(self) -> None:
        watchdog = self._connect_watchdog_task
        self._connect_watchdog_task = None
        if watchdog is not None and not watchdog.done() and watchdog is not asyncio.current_task():
            watchdog.cancel()

    async def run_prewarm(self) -> None:
        """Execute user prewarm hook before signaling readiness to Kubernetes."""
        t0 = time.perf_counter()
        if self.prewarm_fn is not None:
            logger.info("Running bot prewarm hook...")
            res = self.prewarm_fn()
            if inspect.isawaitable(res):
                await res
        self.prewarmed = True
        self.state = PodState.WARM
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        logger.info("Pod %s prewarmed and READY (WARM) in %dms", self.pod_name, elapsed_ms)

    async def activate(self, req: ActivatePodRequest) -> dict[str, Any]:
        """Claim this warm pod for a single session."""
        async with self._get_lock():
            if not self.prewarmed:
                raise HTTPException(status_code=503, detail="Pod is still prewarming")
            if self.draining:
                raise HTTPException(status_code=409, detail="Pod is draining")
            if self.state != PodState.WARM:
                raise HTTPException(
                    status_code=409,
                    detail=f"Pod is not warm (current state: {self.state})",
                )

            self._cancel_connect_watchdog()
            self.state = PodState.ACTIVE
            self._active_request = req
            self._active_runner_args = None
            self._cancel_event = asyncio.Event()
            self._force_stop = False
            self._dtmf_history = []
            self._ws_connected = asyncio.Event()
            self._offer_received = asyncio.Event()
            self._active_session_done = asyncio.Event()
            self._bot_exited = asyncio.Event()

            if req.transport in (
                TransportType.LIVEKIT,
                TransportType.DAILY,
                TransportType.SIP,
                TransportType.MOQ,
            ):
                runner_args = self._build_outbound_args(req)
                self._active_task = self._start_session_task(req, runner_args)
            elif req.transport in (TransportType.WEBSOCKET, TransportType.SMALLWEBRTC):
                self._connect_watchdog_task = asyncio.create_task(
                    self._watch_inbound_connect(req),
                    name=f"connect-watchdog-{req.sessionId}",
                )

            return {
                "accepted": True,
                "sessionId": req.sessionId,
                "podName": self.pod_name,
                "transport": req.transport,
            }

    def _terminate_preconnect_locked(
        self,
        expected_req: ActivatePodRequest | None,
        *,
        status: str,
        exit_reason: str,
    ) -> tuple[asyncio.Task[Any] | None, asyncio.Event | None]:
        """Claim and spawn cleanup for an active pre-connect session (caller holds _get_lock()).

        Idempotent and identity-guarded (H-10): returns ``(cleanup_task, done_event)`` if this
        call claimed teardown, or ``(None, existing_done_event)`` if teardown already started.
        """
        req = self._active_request
        if (
            self.state not in (PodState.ACTIVE, PodState.DRAINING)
            or req is None
            or self._active_task is not None
        ):
            return None, None
        if expected_req is not None and req is not expected_req:
            return None, None
        done_event = self._active_session_done
        if self._bot_exited.is_set():
            return None, done_event
        # Mark bot_exited synchronously so no concurrent /stop, timeout, or late inbound
        # WS/WebRTC connection can start a bot or duplicate teardown for this session.
        self._bot_exited.set()
        self._cancel_connect_watchdog()
        if self._cancel_event is not None:
            self._cancel_event.set()
        handler, self._smallwebrtc_handler = self._smallwebrtc_handler, None
        self._smallwebrtc_pc_id = None
        cleanup = self._spawn_cleanup(
            req,
            None,
            status,
            exit_reason,
            done_event,
            smallwebrtc_handler=handler,
        )
        return cleanup, done_event

    async def _watch_inbound_connect(self, req: ActivatePodRequest) -> None:
        """Fail-safe handshake watchdog if a WS or SmallWebRTC client never connects."""
        connect_timeout_env = float(os.getenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "45"))
        timeout_secs = max(0.05, min(connect_timeout_env, float(req.idleTimeoutSeconds)))
        ready_ev = (
            self._ws_connected if req.transport == TransportType.WEBSOCKET else self._offer_received
        )
        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=timeout_secs)
            return
        except TimeoutError:
            pass
        except asyncio.CancelledError:
            return

        cleanup: asyncio.Task[Any] | None = None
        async with self._get_lock():
            if (
                self.state not in (PodState.ACTIVE, PodState.DRAINING)
                or self._active_request is not req
                or ready_ev.is_set()
                or self._active_task is not None
            ):
                return
            logger.warning(
                "Session %s (%s) timed out after %.1fs waiting for client handshake",
                req.sessionId,
                req.transport,
                timeout_secs,
            )
            self._connect_watchdog_task = None
            cleanup, _ = self._terminate_preconnect_locked(
                req,
                status="timeout",
                exit_reason="Client did not connect within handshake timeout",
            )

        if cleanup is not None:
            with suppress(asyncio.CancelledError):
                await asyncio.shield(cleanup)

    def _build_outbound_args(self, req: ActivatePodRequest) -> RunnerArguments:
        assert self._cancel_event is not None
        common = {
            "session_id": req.sessionId,
            "agent_name": req.agentName,
            "pod_name": self.pod_name,
            "body": req.body,
            "idle_timeout_seconds": req.idleTimeoutSeconds,
            "cancel_event": self._cancel_event,
        }
        if req.transport == TransportType.LIVEKIT:
            return LiveKitRunnerArguments(
                **common,
                url=req.livekitUrl or "",
                token=req.livekitToken or "",
                room_name=req.roomName or "",
            )
        if req.transport == TransportType.DAILY:
            return DailyRunnerArguments(
                **common,
                room_url=req.dailyRoom or "",
                token=req.dailyToken,
            )
        if req.transport == TransportType.SIP:
            sip_password = (
                req.sipPassword if req.sipPassword is not None else os.getenv("SIP_PASS", "")
            )
            return SIPRunnerArguments(
                **common,
                user=req.sipUser or os.getenv("SIP_USER", "voiceplane"),
                domain=req.sipDomain or os.getenv("SIP_DOMAIN", ""),
                password=sip_password,
                transport=(req.sipTransport or os.getenv("SIP_TRANSPORT", "udp")).lower(),
                dialout_uri=req.sipDialoutUri,
            )
        if req.transport == TransportType.MOQ:
            return MOQRunnerArguments(
                **common,
                relay_url=req.moqRelayUrl,
                namespace=req.moqNamespace or f"voiceplane-{req.sessionId[:12]}",
                participant_id=req.moqParticipantId or "bot",
                peer_id=req.moqPeerId or "user",
                verify_ssl=req.moqVerifySsl,
                serve=req.moqServe,
            )
        raise ValueError(f"Unsupported outbound transport: {req.transport}")

    async def handle_websocket(self, websocket: WebSocket, session_id: str) -> None:
        """Accept Gateway-proxied WebSocket and execute `bot(WebSocketRunnerArguments)`."""
        async with self._get_lock():
            req = self._active_request
            if (
                self.state not in (PodState.ACTIVE, PodState.DRAINING)
                or req is None
                or req.sessionId != session_id
            ):
                await websocket.close(code=1008, reason="Unknown or inactive session")
                return
            if req.transport != TransportType.WEBSOCKET:
                await websocket.close(code=1008, reason="Active session is not WebSocket")
                return
            if (
                self._ws_connected.is_set()
                or self._bot_exited.is_set()
                or (self._active_task is not None and not self._active_task.done())
            ):
                await websocket.close(code=1008, reason="Session already has an active connection")
                return
            cancel_event = self._cancel_event
            if cancel_event is None:
                await websocket.close(code=1008, reason="Session is no longer active")
                return

            await websocket.accept()
            self._ws_connected.set()
            self._cancel_connect_watchdog()
            parsed_call_data = CallData.model_validate(req.callData) if req.callData else None
            runner_args = WebSocketRunnerArguments(
                websocket=websocket,
                transport_type=req.telephonyProvider or "websocket",
                session_id=req.sessionId,
                agent_name=req.agentName,
                pod_name=self.pod_name,
                body=req.body,
                call_data=parsed_call_data,
                idle_timeout_seconds=req.idleTimeoutSeconds,
                cancel_event=cancel_event,
            )
            self._active_ws = websocket
            bot_task = self._start_session_task(req, runner_args)
            self._active_task = bot_task

        try:
            with suppress(asyncio.CancelledError):
                await bot_task
        finally:
            if self._active_ws is websocket:
                self._active_ws = None
            with suppress(Exception):
                await websocket.close()

    def _build_ice_servers(self, raw_servers: list[dict[str, Any]] | None) -> list[Any]:
        """Convert JSON ICE server dicts into aiortc/Pipecat IceServer instances."""
        from pipecat.transports.smallwebrtc.connection import IceServer

        result: list[Any] = []
        for entry in raw_servers or []:
            urls = entry.get("urls")
            if not urls:
                continue
            kwargs: dict[str, Any] = {"urls": urls}
            if entry.get("username"):
                kwargs["username"] = str(entry["username"])
            if entry.get("credential"):
                kwargs["credential"] = str(entry["credential"])
            result.append(IceServer(**kwargs))
        return result

    async def handle_smallwebrtc_offer(self, offer: dict[str, Any]) -> dict[str, Any]:
        """Accept SmallWebRTC SDP offer, open aiortc PeerConnection, and invoke bot."""
        sdp_str = str(offer.get("sdp", ""))
        if not sdp_str.strip().startswith("v="):
            raise HTTPException(status_code=400, detail="Invalid SDP offer")
        offer_type = str(offer.get("type", "offer"))
        pc_id = offer.get("pc_id") or offer.get("pcId")
        restart_pc = offer.get("restart_pc") or offer.get("restartPc")

        # pipecat-ai[webrtc] is a hard dependency of the runner (see pyproject.toml).
        from pipecat.transports.smallwebrtc.request_handler import (
            ConnectionMode,
            SmallWebRTCRequest,
            SmallWebRTCRequestHandler,
        )

        async with self._get_lock():
            req = self._active_request
            if (
                self.state not in (PodState.ACTIVE, PodState.DRAINING)
                or req is None
                or self._bot_exited.is_set()
            ):
                raise HTTPException(status_code=409, detail="No active SmallWebRTC session")
            if req.transport != TransportType.SMALLWEBRTC:
                raise HTTPException(status_code=400, detail="Active session is not SmallWebRTC")
            cancel_event = self._cancel_event
            if cancel_event is None:
                raise HTTPException(status_code=409, detail="No active SmallWebRTC session")

            if self._smallwebrtc_handler is None:
                ice_servers = self._build_ice_servers(req.iceServers)
                self._smallwebrtc_handler = SmallWebRTCRequestHandler(
                    ice_servers=ice_servers or None,
                    connection_mode=ConnectionMode.SINGLE,
                )
            handler = self._smallwebrtc_handler

        async def _on_connection(webrtc_connection: Any) -> None:
            async with self._get_lock():
                # POD-11: a late callback from an earlier session's in-flight offer must not
                # start that session's bot (or mark the offer received) for the current one.
                stale = self._active_request is not req or self._cancel_event is not cancel_event
                if not stale:
                    self._offer_received.set()
                    self._cancel_connect_watchdog()
                # Guard against duplicate bot pipelines during WebRTC SDP renegotiations, and
                # against restarting the bot while a finished session is still cleaning up.
                if (
                    not stale
                    and (self._active_task is None or self._active_task.done())
                    and not self._bot_exited.is_set()
                ):
                    runner_args = SmallWebRTCRunnerArguments(
                        session_id=req.sessionId,
                        agent_name=req.agentName,
                        pod_name=self.pod_name,
                        body=req.body,
                        idle_timeout_seconds=req.idleTimeoutSeconds,
                        cancel_event=cancel_event,
                        webrtc_connection=webrtc_connection,
                        offer_type=offer_type,
                        ice_servers=req.iceServers or [],
                    )
                    self._active_task = self._start_session_task(req, runner_args)
            if stale:
                logger.warning(
                    "Ignoring SmallWebRTC connection for session %s: no longer the active session",
                    req.sessionId,
                )
                with suppress(Exception):
                    await webrtc_connection.disconnect()

        sw_req = SmallWebRTCRequest(
            sdp=sdp_str,
            type=offer_type,
            pc_id=str(pc_id) if pc_id else None,
            restart_pc=bool(restart_pc) if restart_pc is not None else None,
            request_data=offer.get("request_data") or offer.get("requestData"),
        )
        answer = await handler.handle_web_request(sw_req, _on_connection)
        if not answer:
            raise HTTPException(status_code=500, detail="SmallWebRTC produced no SDP answer")
        if isinstance(answer, dict) and answer.get("pc_id"):
            self._smallwebrtc_pc_id = str(answer["pc_id"])
        return answer

    async def handle_smallwebrtc_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Accept trickle ICE candidates (PATCH /api/offer) for an active SmallWebRTC session."""
        if self._smallwebrtc_handler is None:
            raise HTTPException(status_code=404, detail="No active SmallWebRTC peer connection")
        from pipecat.transports.smallwebrtc.request_handler import (
            IceCandidate,
            SmallWebRTCPatchRequest,
        )

        pc_id = str(patch.get("pc_id") or patch.get("pcId") or "")
        raw_candidates = patch.get("candidates") or []
        candidates: list[Any] = []
        for item in raw_candidates:
            if not isinstance(item, dict):
                continue
            cand_str = str(item.get("candidate", ""))
            sdp_mid = item.get("sdp_mid") if "sdp_mid" in item else item.get("sdpMid")
            mline = (
                item.get("sdp_mline_index")
                if "sdp_mline_index" in item
                else item.get("sdpMLineIndex", 0)
            )
            candidates.append(
                IceCandidate(
                    candidate=cand_str,
                    sdp_mid=str(sdp_mid) if sdp_mid is not None else "0",
                    sdp_mline_index=int(mline) if mline is not None else 0,
                )
            )
        await self._smallwebrtc_handler.handle_patch_request(
            SmallWebRTCPatchRequest(pc_id=pc_id, candidates=candidates)
        )
        return {"status": "ok", "acceptedCandidates": len(candidates)}

    async def _dispatch_dtmf(self, digits: str) -> dict[str, Any]:
        """Dispatch outbound DTMF digits into the active session pipeline, timeline, and hooks."""
        req = self._active_request
        if self.state not in (PodState.ACTIVE, PodState.DRAINING) or req is None:
            raise HTTPException(status_code=409, detail="No active session")

        self._dtmf_history.append(digits)
        runner_args = self._active_runner_args
        collector = getattr(runner_args, "timeline", None) if runner_args is not None else None
        pipeline_task = (
            getattr(runner_args, "_pipeline_task", None) if runner_args is not None else None
        )

        dispatched_digits: list[str] = []
        for ch in digits:
            if ch in ("w", "W"):
                await asyncio.sleep(0.5 if ch == "w" else 1.0)
                continue
            digit = ch.upper()
            dispatched_digits.append(digit)
            if collector is not None:
                collector.record(
                    category="dtmf",
                    event_type="bot.dtmf",
                    actor="bot",
                    title=f"DTMF keypad: {digit}",
                    payload={"digit": digit},
                )
            if pipeline_task is not None and hasattr(pipeline_task, "queue_frame"):
                with suppress(Exception):
                    from pipecat.frames.frames import KeypadEntry, OutputDTMFFrame

                    frame = OutputDTMFFrame(button=KeypadEntry(digit))
                    frame._voiceplane_dtmf_recorded = True  # type: ignore[attr-defined]
                    await pipeline_task.queue_frame(frame)

        if runner_args is not None:
            callbacks: list[Callable[[str], Any]] = []
            direct_cb = getattr(runner_args, "on_dtmf", None)
            if callable(direct_cb):
                callbacks.append(direct_cb)
            for cb in getattr(runner_args, "_dtmf_callbacks", None) or []:
                if callable(cb):
                    callbacks.append(cb)
            for cb in callbacks:
                res = cb(digits)
                if inspect.isawaitable(res):
                    await res

        return {
            "sent": True,
            "digits": digits,
            "dispatched": "".join(dispatched_digits),
            "sessionId": req.sessionId,
        }

    async def _dispatch_transfer(
        self,
        transfer_to: str,
        mode: str = "cold",
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a Direct SIP call transfer via custom hooks or Pipecat SIPTransport.

        Follows Pipecat's native ``SIPTransport`` semantics:
        - ``cold`` -> ``sip_refer({"toEndPoint": uri})`` (blind SIP REFER)
        - ``warm`` -> ``sip_attended_transfer({"toEndPoint": uri})`` (consult leg + REFER/Replaces)
        """
        req = self._active_request
        if self.state not in (PodState.ACTIVE, PodState.DRAINING) or req is None:
            raise HTTPException(status_code=409, detail="No active session")

        uri = transfer_to.strip()
        if not uri.lower().startswith(("sip:", "sips:", "tel:")):
            uri = f"sip:{uri}" if "@" in uri else f"tel:{uri}"

        runner_args = self._active_runner_args
        collector = getattr(runner_args, "timeline", None) if runner_args is not None else None
        if collector is not None:
            collector.record(
                category="lifecycle",
                event_type="session.transfer",
                actor="system",
                title=f"SIP transfer ({mode}) to {uri}",
                payload={"transferTo": uri, "mode": mode},
            )

        hdrs = dict(headers or {})
        if runner_args is not None:
            callbacks: list[Callable[..., Any]] = []
            direct_cb = getattr(runner_args, "on_transfer", None)
            if callable(direct_cb):
                callbacks.append(direct_cb)
            for cb in getattr(runner_args, "_transfer_callbacks", None) or []:
                if callable(cb):
                    callbacks.append(cb)
            if callbacks:
                for cb in callbacks:
                    res = cb(uri, mode, hdrs)
                    if inspect.isawaitable(res):
                        await res
                return {
                    "transferred": True,
                    "transferTo": uri,
                    "mode": mode,
                    "sessionId": req.sessionId,
                    "via": "callback",
                }

        transport = getattr(runner_args, "_transport", None) if runner_args is not None else None
        if transport is not None:
            settings: dict[str, Any] = {"toEndPoint": uri}
            if hdrs:
                settings["headers"] = hdrs
            err: str | None = None
            if mode == "warm" and callable(getattr(transport, "sip_attended_transfer", None)):
                err = await transport.sip_attended_transfer(settings)
            elif mode == "cold" and callable(getattr(transport, "sip_refer", None)):
                err = await transport.sip_refer(settings)
            elif callable(getattr(transport, "sip_call_transfer", None)):
                err = await transport.sip_call_transfer(settings)
            elif callable(getattr(transport, "sip_refer", None)):
                err = await transport.sip_refer(settings)
            else:
                raise HTTPException(
                    status_code=501,
                    detail="Active transport does not support SIP call transfers",
                )
            if err:
                raise HTTPException(status_code=502, detail=f"SIP transfer failed: {err}")
            return {
                "transferred": True,
                "transferTo": uri,
                "mode": mode,
                "sessionId": req.sessionId,
                "via": "sip_transport",
            }

        raise HTTPException(
            status_code=501,
            detail=(
                "No SIPTransport or transfer handler is attached to this session "
                "(use create_voiceplane_transport(), SIPTransport, or "
                "args.register_transfer_handler())"
            ),
        )

    async def stop_active_session(self, reason: str = "stopped_by_gateway") -> dict[str, Any]:
        """Gracefully signal the running bot pipeline to end, cancelling if it stalls."""
        self._force_stop = True
        self._cancel_connect_watchdog()
        if self._cancel_event is not None:
            self._cancel_event.set()

        ws = self._active_ws
        if ws is not None:
            with suppress(Exception):
                await ws.close(code=1000, reason=reason[:120])

        runner_args = self._active_runner_args
        pipeline_task = (
            getattr(runner_args, "_pipeline_task", None) if runner_args is not None else None
        )
        if pipeline_task is not None and hasattr(pipeline_task, "cancel"):
            with suppress(Exception):
                await asyncio.wait_for(pipeline_task.cancel(reason=reason), timeout=1.0)

        task = self._active_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            bot_exited = self._bot_exited
            session_done = self._active_session_done
            grace = _STOP_GRACE_WS_SECONDS if ws is not None else _STOP_GRACE_SECONDS
            # Wait for the bot itself to exit, not for the whole session: the timeline flush,
            # recording upload and completion callback run in their own task, which cancelling
            # the session task cannot interrupt (POD-3).
            if not await _wait_event(bot_exited, grace):
                logger.warning(
                    "Pod %s active session did not exit within %.1fs on /stop; cancelling task",
                    self.pod_name,
                    grace,
                )
                task.cancel()
            await _wait_event(session_done, _STOP_CLEANUP_WAIT_SECONDS)
        elif task is None and self.state in (PodState.ACTIVE, PodState.DRAINING):
            # Session was stopped before any inbound WS/WebRTC client connected (H-10):
            # route through _terminate_preconnect_locked -> _spawn_cleanup so teardown is
            # identity-guarded, tracked in _cleanup_tasks, and releases Cooldown pods to WARM
            # before notifying the gateway (POD-10) even if /stop's request handler is cancelled.
            done_event: asyncio.Event | None = None
            async with self._get_lock():
                if self._active_task is None and self.state in (PodState.ACTIVE, PodState.DRAINING):
                    _, done_event = self._terminate_preconnect_locked(
                        None,
                        status="cancelled",
                        exit_reason=reason,
                    )
            if done_event is not None:
                await _wait_event(done_event, _STOP_CLEANUP_WAIT_SECONDS)

        return {"stopped": True, "reason": reason}

    async def begin_drain(self) -> None:
        """Mark pod as draining; wait for active calls unless force-stopped."""
        self.draining = True
        if self.state in (PodState.ACTIVE, PodState.DRAINING):
            if self._force_stop or (self._cancel_event is not None and self._cancel_event.is_set()):
                logger.info(
                    "Pod %s shutting down after explicit stop; cancelling any remaining task",
                    self.pod_name,
                )
                self._cancel_connect_watchdog()
                task = self._active_task
                if task is not None and not task.done():
                    task.cancel()
                elif task is None:
                    async with self._get_lock():
                        self._terminate_preconnect_locked(
                            None, status="cancelled", exit_reason="Pod shutting down"
                        )
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._active_session_done.wait(), timeout=5.0)
            else:
                self.state = PodState.DRAINING
                logger.info(
                    "Pod %s entering DRAINING state, waiting for active call...", self.pod_name
                )
                req = self._active_request
                wait_cap = float(req.maxDurationSeconds) + 15.0 if req is not None else 60.0
                try:
                    await asyncio.wait_for(self._active_session_done.wait(), timeout=wait_cap)
                except TimeoutError:
                    logger.warning(
                        "Pod %s begin_drain timed out after %.0fs; cancelling active task",
                        self.pod_name,
                        wait_cap,
                    )
                    task = self._active_task
                    if task is not None and not task.done():
                        task.cancel()
                    elif task is None:
                        async with self._get_lock():
                            self._terminate_preconnect_locked(
                                None, status="timeout", exit_reason="Pod drain timed out"
                            )
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._active_session_done.wait(), timeout=5.0)
        # The session releases the pod before its completion callback is sent (POD-10), so the
        # state can already be WARM/TERMINATED while that callback (and the recording upload)
        # is in flight. Don't let shutdown cut it off.
        pending_cleanup = [t for t in self._cleanup_tasks if not t.done()]
        if pending_cleanup:
            logger.info(
                "Pod %s waiting for %d session cleanup task(s) before shutdown",
                self.pod_name,
                len(pending_cleanup),
            )
            await asyncio.wait(pending_cleanup, timeout=_SESSION_CLEANUP_TIMEOUT_SECONDS)
        self.state = PodState.TERMINATED

    def _start_session_task(
        self, req: ActivatePodRequest, runner_args: RunnerArguments
    ) -> asyncio.Task[Any]:
        """Create the session task; a done-callback covers a cancel that lands before it starts."""
        done_event = self._active_session_done
        bot_exited = self._bot_exited
        task = asyncio.create_task(
            self._run_session_wrapper(
                req, runner_args, done_event=done_event, bot_exited=bot_exited
            ),
            name=f"session-{req.sessionId}",
        )
        task.add_done_callback(lambda t: self._on_session_task_done(t, req, done_event, bot_exited))
        return task

    def _on_session_task_done(
        self,
        task: asyncio.Task[Any],
        req: ActivatePodRequest,
        done_event: asyncio.Event,
        bot_exited: asyncio.Event,
    ) -> None:
        # The wrapper sets bot_exited first thing in its finally. If it is unset, the task was
        # cancelled before its first step, so its try/finally never ran and nothing would
        # release the pod or report the session.
        if bot_exited.is_set():
            return
        bot_exited.set()
        try:
            self._spawn_cleanup(
                req, None, "cancelled", "Session cancelled before it started", done_event
            )
        except RuntimeError:  # event loop is closing
            self._release_session(req)
            done_event.set()

    def _spawn_cleanup(
        self,
        req: ActivatePodRequest,
        collector: SessionTimelineCollector | None,
        status: str,
        exit_reason: str | None,
        done_event: asyncio.Event,
        smallwebrtc_handler: Any = None,
    ) -> asyncio.Task[Any]:
        cleanup = asyncio.get_running_loop().create_task(
            self._finish_session(
                req,
                collector,
                status,
                exit_reason,
                done_event,
                smallwebrtc_handler=smallwebrtc_handler,
            ),
            name=f"session-cleanup-{req.sessionId}",
        )
        self._cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._cleanup_tasks.discard)
        return cleanup

    async def _run_session_wrapper(
        self,
        req: ActivatePodRequest,
        runner_args: RunnerArguments,
        *,
        done_event: asyncio.Event | None = None,
        bot_exited: asyncio.Event | None = None,
    ) -> None:
        done_event = done_event if done_event is not None else self._active_session_done
        bot_exited = bot_exited if bot_exited is not None else self._bot_exited
        status = "completed"
        exit_reason: str | None = None
        collector = SessionTimelineCollector(
            session_id=req.sessionId,
            pod_name=self.pod_name,
            events_url=derive_events_url(req.gatewayCallbackUrl),
            callback_token=req.callbackToken,
            callback_key=self.callback_key,
            capture_transcripts=req.captureTranscripts,
            capture_tool_payloads=req.captureToolPayloads,
            record_audio=req.recordAudio,
        )
        runner_args.timeline = collector
        self._active_runner_args = runner_args
        if self.dev_mode:
            self._last_timeline = collector
            self._last_recording_wav = None
        else:
            self._last_timeline = None
            self._last_recording_wav = None
        collector.start()
        ctx_token = set_current_runner_args(runner_args)
        try:
            await asyncio.wait_for(
                self.bot_fn(runner_args),
                timeout=float(req.maxDurationSeconds),
            )
            if self._force_stop:
                status = "cancelled"
                exit_reason = "Session stopped by control plane"
        except TimeoutError:
            status = "timeout"
            exit_reason = f"Exceeded maxDurationSeconds ({req.maxDurationSeconds}s)"
            logger.warning("Session %s timed out after %ss", req.sessionId, req.maxDurationSeconds)
        except asyncio.CancelledError:
            status = "cancelled"
            exit_reason = "Session cancelled"
        except WebSocketDisconnect:
            status = "cancelled" if self._force_stop else "completed"
            exit_reason = (
                "Session stopped by control plane"
                if self._force_stop
                else "WebSocket client disconnected"
            )
        except Exception as exc:
            status = "error"
            exit_reason = f"{type(exc).__name__}: {exc}"
            collector.record(
                category="error",
                event_type="bot.exception",
                actor="system",
                title=f"Unhandled {type(exc).__name__}",
                text=str(exc),
                status="error",
            )
            logger.exception("Session %s failed with error", req.sessionId)
        finally:
            # Everything up to the spawn is synchronous, so a cancel can't interrupt it.
            reset_current_runner_args(ctx_token)
            bot_exited.set()
            self._cancel_connect_watchdog()
            handler, self._smallwebrtc_handler = self._smallwebrtc_handler, None
            self._smallwebrtc_pc_id = None
            # The slow I/O (timeline flush, recording upload, completion callback) and the state
            # reset run in their own task with their own deadlines (POD-3): cancelling this task
            # (/stop, drain) only stops the wait below, never the callback or the reset.
            cleanup = self._spawn_cleanup(
                req, collector, status, exit_reason, done_event, smallwebrtc_handler=handler
            )
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                logger.info(
                    "Session %s task cancelled during cleanup; cleanup continues in background",
                    req.sessionId,
                )
                raise

    async def _finish_session(
        self,
        req: ActivatePodRequest,
        collector: SessionTimelineCollector | None,
        status: str,
        exit_reason: str | None,
        done_event: asyncio.Event,
        *,
        smallwebrtc_handler: Any = None,
    ) -> None:
        """Post-session I/O, then release the pod. The release and done event always happen."""
        released = False
        should_exit = False
        try:
            if smallwebrtc_handler is not None:
                with suppress(Exception):
                    async with asyncio.timeout(5.0):
                        await smallwebrtc_handler.close()
            if collector is not None:
                await self._flush_session_artifacts(req, collector)
            metrics = collector.summary_metrics() if collector is not None else {}
            # POD-10: a reusable pod goes back to WARM before the gateway hears of completion,
            # since the gateway re-registers it as warm then and a claim must not get 409.
            # Pods that won't be reused (Never policy, draining) still flip to TERMINATED only
            # after the callback, as before.
            if not self.draining and self.reuse_policy != ReusePolicy.NEVER:
                should_exit = self._release_session(req)
                released = True
            try:
                async with asyncio.timeout(_COMPLETE_CALLBACK_TIMEOUT_SECONDS):
                    await self._notify_gateway_complete(req, status, exit_reason, metrics=metrics)
            except TimeoutError:
                logger.warning(
                    "Completion callback for session %s timed out after %.0fs",
                    req.sessionId,
                    _COMPLETE_CALLBACK_TIMEOUT_SECONDS,
                )
        except Exception:
            logger.exception("Session %s cleanup failed", req.sessionId)
        finally:
            if not released:
                should_exit = self._release_session(req)
            done_event.set()
            if should_exit:
                logger.info(
                    "Session %s finished (reusePolicy=%s); terminating pod cleanly",
                    req.sessionId,
                    self.reuse_policy,
                )
                with suppress(RuntimeError):
                    asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)

    async def _flush_session_artifacts(
        self, req: ActivatePodRequest, collector: SessionTimelineCollector
    ) -> None:
        """Ship the remaining timeline events and the call recording, each under a deadline."""
        try:
            async with asyncio.timeout(_TIMELINE_CLOSE_TIMEOUT_SECONDS):
                await collector.close()
        except Exception:  # includes TimeoutError
            logger.warning("Failed flushing timeline for session %s", req.sessionId, exc_info=True)

        recorder = collector.audio_recorder
        if not (req.recordAudio and recorder is not None and recorder.has_audio):
            return
        try:
            async with asyncio.timeout(_RECORDING_UPLOAD_TIMEOUT_SECONDS):
                wav_bytes = await asyncio.to_thread(recorder.to_wav_bytes)
                if self.dev_mode and self._last_timeline is collector:
                    self._last_recording_wav = wav_bytes
                recording_url = derive_recording_url(req.gatewayCallbackUrl)
                if recording_url:
                    await self._upload_session_recording(req, recording_url, wav_bytes)
        except Exception:  # includes TimeoutError
            logger.warning(
                "Failed preparing/uploading audio recording for session %s",
                req.sessionId,
                exc_info=True,
            )
        finally:
            if not self.dev_mode:
                recorder.clear()

    def _release_session(self, req: ActivatePodRequest) -> bool:
        """Return the pod to WARM (or TERMINATED) after ``req``; return whether to exit.

        Synchronous on purpose: with no ``await`` it can't be interrupted by a cancel and
        can't interleave with ``activate`` (which mutates the same fields without awaiting).
        Identity-guarded and idempotent: it never touches a later session's state.
        """
        if self._active_request is not req:
            return False
        self._active_request = None
        self._active_task = None
        self._active_runner_args = None
        self._cancel_event = None
        if self.draining or self.reuse_policy == ReusePolicy.NEVER:
            self.state = PodState.TERMINATED
            return self.auto_exit_on_complete and not self.draining
        self.state = PodState.WARM
        return False

    async def _upload_session_recording(
        self, req: ActivatePodRequest, recording_url: str, wav_bytes: bytes
    ) -> None:
        """Upload signed RIFF WAV audio recording to ``POST /internal/sessions/{id}/recording``."""
        max_attempts = len(_RECORDING_RETRY_BACKOFFS) + 1
        for attempt in range(max_attempts):
            try:
                resp = await post_signed_callback(
                    recording_url,
                    wav_bytes,
                    callback_token=req.callbackToken,
                    callback_key=self.callback_key,
                    content_type="audio/wav",
                )
                if resp.status_code < 400:
                    return
                if (resp.status_code >= 500 or resp.status_code == 401) and attempt < len(
                    _RECORDING_RETRY_BACKOFFS
                ):
                    await asyncio.sleep(_RECORDING_RETRY_BACKOFFS[attempt])
                    continue
                logger.warning(
                    "Gateway returned %s uploading recording for session %s",
                    resp.status_code,
                    req.sessionId,
                )
                return
            except httpx.HTTPError:
                if attempt < len(_RECORDING_RETRY_BACKOFFS):
                    await asyncio.sleep(_RECORDING_RETRY_BACKOFFS[attempt])
                    continue
                logger.warning(
                    "Failed uploading WAV recording for session %s to %s",
                    req.sessionId,
                    recording_url,
                    exc_info=True,
                )

    async def _notify_gateway_complete(
        self,
        req: ActivatePodRequest,
        status: str,
        exit_reason: str | None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        if not req.gatewayCallbackUrl:
            return
        try:
            # exitReason is capped at 1024 chars by the model; a bot that died with a long
            # error message must still report (POD-3).
            payload = SessionCompletionRequest(
                podName=self.pod_name,
                status=status,  # type: ignore[arg-type]
                exitReason=_truncate_exit_reason(exit_reason),
                metrics=metrics or {},
            )
            raw_body = payload.model_dump_json().encode("utf-8")
        except Exception:
            logger.warning(
                "Could not build completion callback for session %s",
                req.sessionId,
                exc_info=True,
            )
            return
        max_attempts = len(_COMPLETE_RETRY_BACKOFFS) + 1
        for attempt in range(max_attempts):
            try:
                resp = await post_signed_callback(
                    req.gatewayCallbackUrl,
                    raw_body,
                    callback_token=req.callbackToken,
                    callback_key=self.callback_key,
                )
                if resp.status_code < 400:
                    return
                if (resp.status_code >= 500 or resp.status_code == 401) and attempt < len(
                    _COMPLETE_RETRY_BACKOFFS
                ):
                    await asyncio.sleep(_COMPLETE_RETRY_BACKOFFS[attempt])
                    continue
                logger.warning(
                    "Gateway returned HTTP %s on completion callback for session %s",
                    resp.status_code,
                    req.sessionId,
                )
                return
            except httpx.HTTPError:
                if attempt < len(_COMPLETE_RETRY_BACKOFFS):
                    await asyncio.sleep(_COMPLETE_RETRY_BACKOFFS[attempt])
                    continue
                logger.warning(
                    "Failed to report session %s completion to %s after %d attempts",
                    req.sessionId,
                    req.gatewayCallbackUrl,
                    max_attempts,
                    exc_info=True,
                )
            except Exception:
                logger.warning(
                    "Unexpected error reporting session %s completion to %s",
                    req.sessionId,
                    req.gatewayCallbackUrl,
                    exc_info=True,
                )
                return


def _sanitize_header_token(value: str) -> str:
    return "".join(ch for ch in value if 0x20 <= ord(ch) <= 0x7E and ch not in ("\r", "\n"))


def _format_whip_ice_link_headers(ice_servers: list[dict[str, Any]] | None) -> list[str]:
    """Format ICE servers as RFC 9725 §4.4 Link headers for WHIP clients."""
    links: list[str] = []
    for entry in ice_servers or []:
        raw_urls = entry.get("urls")
        urls = [raw_urls] if isinstance(raw_urls, str) else list(raw_urls or [])
        username = entry.get("username")
        credential = entry.get("credential")
        for url in urls:
            u = _sanitize_header_token(str(url).strip()).replace("<", "").replace(">", "")
            if not u or ";" in u:
                continue
            parts = [f"<{u}>", 'rel="ice-server"']
            if username:
                safe_u = (
                    _sanitize_header_token(str(username)).replace("\\", "\\\\").replace('"', '\\"')
                )
                parts.append(f'username="{safe_u}"')
            if credential:
                safe_c = (
                    _sanitize_header_token(str(credential))
                    .replace("\\", "\\\\")
                    .replace('"', '\\"')
                )
                parts.append(f'credential="{safe_c}"')
                parts.append('credential-type="password"')
            links.append("; ".join(parts))
    return links


def _parse_trickle_ice_sdpfrag(body: str) -> list[dict[str, Any]]:
    """Parse an RFC 8840 application/trickle-ice-sdpfrag payload into candidate dicts."""
    candidates: list[dict[str, Any]] = []
    mline_idx = -1
    current_mid = "0"
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("m="):
            mline_idx += 1
            current_mid = str(mline_idx)
        elif line.startswith("a=mid:"):
            current_mid = line[len("a=mid:") :].strip() or str(max(0, mline_idx))
        elif line.startswith("a=candidate:"):
            candidates.append(
                {
                    "candidate": line[len("a=") :],
                    "sdp_mid": current_mid,
                    "sdp_mline_index": max(0, mline_idx),
                }
            )
        elif line == "a=end-of-candidates":
            candidates.append(
                {
                    "candidate": "",
                    "sdp_mid": current_mid,
                    "sdp_mline_index": max(0, mline_idx),
                }
            )
    return candidates


# Paths reachable without the per-session token: health probes, and the HMAC-signed control
# endpoints (/activate, /stop, /dtmf, /transfer) which carry their own authentication.
_PUBLIC_RUNNER_PATHS = frozenset(
    {"/healthz/live", "/healthz/ready", "/status", "/activate", "/stop", "/dtmf", "/transfer"}
)


class SessionTokenMiddleware:
    """Require the gateway-issued per-session token on every media/RPC route (M3).

    Covers /ws/{session}, /api/offer, /api/whip (POST/PATCH/DELETE) and any custom bot routes:
    nothing that can drive or hijack the active session is reachable by other pods on the
    network without the token the gateway sent in the activate payload.
    """

    def __init__(self, app: Any, runner: AgentRunner) -> None:
        self.app = app
        self.runner = runner

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if (
            self.runner.dev_mode
            or scope["type"] not in ("http", "websocket")
            or scope.get("path") in _PUBLIC_RUNNER_PATHS
        ):
            await self.app(scope, receive, send)
            return
        presented = ""
        for name, value in scope.get("headers") or []:
            if name == b"x-voiceplane-session-token":
                presented = value.decode("latin-1")
                break
        req = self.runner._active_request
        expected = req.sessionAccessToken if req is not None else None
        if expected and presented and hmac.compare_digest(presented, expected):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "Unauthorized"})
            return
        response = JSONResponse({"detail": "Unauthorized"}, status_code=401)
        await response(scope, receive, send)


def create_runner_app(
    runner: AgentRunner,
    register_routes_fn: Callable[[FastAPI], None] | None = None,
    *,
    dev_mode: bool = False,
) -> FastAPI:
    """Build the FastAPI application exposing runner health, activation, and transport routes."""
    if dev_mode or runner.dev_mode:
        from voiceplane_runner.dev import configure_dev_runner

        configure_dev_runner(runner)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runner.run_prewarm()
        yield
        await runner.begin_drain()

    # No interactive docs: they are HTML+script served through the session proxy (C3).
    app = FastAPI(
        title="voiceplane-runner",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(SessionTokenMiddleware, runner=runner)

    @app.get("/healthz/live")
    async def liveness() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/healthz/ready")
    async def readiness() -> JSONResponse:
        if (
            runner.prewarmed
            and not runner.draining
            and runner.state in (PodState.WARM, PodState.ACTIVE)
        ):
            return JSONResponse({"status": "ready", "state": runner.state}, status_code=200)
        return JSONResponse(
            {"status": "draining" if runner.draining else "not_ready", "state": runner.state},
            status_code=503,
        )

    @app.get("/status")
    async def status() -> dict[str, Any]:
        # No session identifiers here (M3): this endpoint is unauthenticated.
        return {
            "podName": runner.pod_name,
            "state": runner.state,
            "prewarmed": runner.prewarmed,
            "draining": runner.draining,
            "uptimeSeconds": round(time.time() - runner.started_at, 2),
        }

    seen_nonces: dict[str, float] = {}

    async def _verify_internal(request: Request) -> None:
        if not runner.command_key:
            if (
                runner.dev_mode
                or os.getenv("VOICEPLANE_RUNNER_INSECURE_DEV", "false").lower() == "true"
            ):
                return
            # Fail closed (M3): no key means no gateway can be authenticated.
            raise HTTPException(status_code=503, detail="Runner command key is not configured")
        body = await request.body()
        nonce_hdr = request.headers.get("X-Voiceplane-Nonce")
        ok = verify_internal_request(
            secret=runner.command_key,
            body=body,
            timestamp_header=request.headers.get("X-Voiceplane-Timestamp"),
            signature_header=request.headers.get("X-Voiceplane-Signature"),
            method=request.method,
            path=request.url.path,
            nonce_header=nonce_hdr,
            version_header=request.headers.get("X-Voiceplane-Sig-Version"),
        )
        if not ok:
            raise HTTPException(status_code=401, detail="Invalid internal HMAC signature")
        if nonce_hdr:
            now = time.time()
            # Evict expired nonces
            for old_nonce, exp in list(seen_nonces.items()):
                if exp < now:
                    del seen_nonces[old_nonce]
            if nonce_hdr in seen_nonces:
                raise HTTPException(status_code=401, detail="Replayed internal request nonce")
            seen_nonces[nonce_hdr] = now + 150.0

    @app.post("/activate")
    async def activate(request: Request) -> dict[str, Any]:
        # Authenticate before parsing: unsigned callers learn nothing about the payload.
        await _verify_internal(request)
        try:
            req = ActivatePodRequest.model_validate_json(await request.body())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid activation payload") from exc
        return await runner.activate(req)

    @app.post("/stop")
    async def stop(request: Request) -> dict[str, Any]:
        await _verify_internal(request)
        return await runner.stop_active_session()

    @app.post("/dtmf")
    async def dtmf(request: Request) -> dict[str, Any]:
        await _verify_internal(request)
        try:
            payload = SessionDtmfRequest.model_validate_json(await request.body())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid DTMF payload") from exc
        return await runner._dispatch_dtmf(payload.digits)

    @app.post("/transfer")
    async def transfer(request: Request) -> dict[str, Any]:
        await _verify_internal(request)
        try:
            payload = SessionTransferRequest.model_validate_json(await request.body())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid transfer payload") from exc
        return await runner._dispatch_transfer(
            payload.transferTo,
            mode=payload.mode,
            headers=payload.headers,
        )

    @app.websocket("/ws/{session_id}")
    async def ws_endpoint(websocket: WebSocket, session_id: str) -> None:
        await runner.handle_websocket(websocket, session_id)

    def _build_whip_sdp_response(answer: dict[str, Any]) -> Response:
        raw_pc_id = str(answer.get("pc_id") or runner._smallwebrtc_pc_id or "default")
        safe_pc_id = (
            _sanitize_header_token(raw_pc_id).replace("\\", "").replace('"', "") or "default"
        )
        resp = Response(
            content=str(answer.get("sdp", "")),
            status_code=201,
            media_type="application/sdp",
            headers={
                "Location": f"/api/whip/{quote(safe_pc_id, safe='')}",
                "ETag": f'"{safe_pc_id}"',
                "Accept-Patch": "application/trickle-ice-sdpfrag",
            },
        )
        ice_servers = runner._active_request.iceServers if runner._active_request else []
        for link in _format_whip_ice_link_headers(ice_servers):
            resp.headers.append("Link", link)
        return resp

    def _content_type(request: Request) -> str:
        return (request.headers.get("content-type") or "").lower()

    async def _offer_response(request: Request, *, raw_sdp: bool) -> Response:
        """Answer a raw application/sdp offer as WHIP (201 + Location/ETag) or JSON as JSON."""
        if raw_sdp:
            sdp = (await request.body()).decode("utf-8", errors="replace")
            answer = await runner.handle_smallwebrtc_offer({"sdp": sdp, "type": "offer"})
            return _build_whip_sdp_response(answer)
        return JSONResponse(await runner.handle_smallwebrtc_offer(await request.json()))

    async def _patch_response(
        request: Request, *, sdpfrag: bool, pc_id: str | None = None
    ) -> Response:
        """Apply trickle ICE from an RFC 8840 sdpfrag (204) or a JSON patch (200 JSON)."""
        if not sdpfrag:
            patch = await request.json()
            if pc_id and not patch.get("pc_id"):
                patch["pc_id"] = pc_id
            return JSONResponse(await runner.handle_smallwebrtc_patch(patch))
        raw_frag = (await request.body()).decode("utf-8", errors="replace")
        if_match = (request.headers.get("if-match") or "").strip().strip('"')
        resolved_pc_id = (
            pc_id
            or (if_match if if_match and if_match != "*" else None)
            or runner._smallwebrtc_pc_id
            or ""
        )
        candidates = _parse_trickle_ice_sdpfrag(raw_frag)
        await runner.handle_smallwebrtc_patch({"pc_id": resolved_pc_id, "candidates": candidates})
        return Response(status_code=204)

    # /api/offer defaults to JSON (Pipecat client); /api/whip defaults to raw SDP (RFC 9725).
    @app.post("/api/offer")
    async def smallwebrtc_offer(request: Request) -> Response:
        return await _offer_response(
            request, raw_sdp=_content_type(request).startswith("application/sdp")
        )

    @app.patch("/api/offer")
    async def smallwebrtc_patch(request: Request) -> Response:
        return await _patch_response(
            request,
            sdpfrag=_content_type(request).startswith("application/trickle-ice-sdpfrag"),
        )

    @app.post("/api/whip")
    async def whip_offer(request: Request) -> Response:
        """RFC 9725 WHIP ingress endpoint accepting raw application/sdp or JSON offers."""
        return await _offer_response(
            request, raw_sdp=not _content_type(request).startswith("application/json")
        )

    @app.patch("/api/whip")
    @app.patch("/api/whip/{pc_id}")
    async def whip_patch(request: Request, pc_id: str | None = None) -> Response:
        """RFC 9725 / RFC 8840 WHIP trickle ICE endpoint."""
        return await _patch_response(
            request,
            sdpfrag=not _content_type(request).startswith("application/json"),
            pc_id=pc_id,
        )

    @app.delete("/api/whip")
    @app.delete("/api/whip/{pc_id}")
    async def whip_delete(pc_id: str | None = None) -> dict[str, Any]:
        """RFC 9725 WHIP session teardown endpoint."""
        return await runner.stop_active_session(reason="whip_delete")

    if runner.dev_mode:
        from voiceplane_runner.dev import mount_dev_routes

        mount_dev_routes(app, runner)

    if register_routes_fn is not None:
        register_routes_fn(app)

    return app
