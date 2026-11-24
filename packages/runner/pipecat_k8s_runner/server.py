"""FastAPI runner server for pod pre-warming, activation, WS handoff, and graceful drain."""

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
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pipecat_k8s_common.auth import sign_internal_request, verify_internal_request
from pipecat_k8s_common.constants import PodState, ReusePolicy, TransportType
from pipecat_k8s_common.models import ActivatePodRequest, SessionCompletionRequest

from pipecat_k8s_runner.timeline import SessionTimelineCollector, derive_events_url
from pipecat_k8s_runner.types import (
    CallData,
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    MOQRunnerArguments,
    RunnerArguments,
    SIPRunnerArguments,
    SmallWebRTCRunnerArguments,
    WebSocketRunnerArguments,
)

logger = logging.getLogger("pipecat_k8s_runner")

BotFunc = Callable[[RunnerArguments], Awaitable[Any]]
PrewarmFunc = Callable[[], Awaitable[Any] | Any]


def load_bot_entrypoint(target: str) -> tuple[BotFunc, PrewarmFunc | None, Any]:
    """Load `module:func` entrypoint, optional `prewarm` hook, and optional `register_routes`."""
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
    ) -> None:
        self.bot_fn = bot_fn
        self.prewarm_fn = prewarm_fn
        self.pod_name = pod_name or os.getenv("POD_NAME", "local-runner")
        # C1: only keys derived for THIS pod, one per direction. The cluster master secret
        # never reaches tenant code.
        self.command_key = os.getenv("PIPECAT_RUNNER_COMMAND_KEY", "")
        self.callback_key = os.getenv("PIPECAT_RUNNER_CALLBACK_KEY", "")
        self.reuse_policy = (
            ReusePolicy(reuse_policy)
            if isinstance(reuse_policy, str)
            else reuse_policy
        )
        self.auto_exit_on_complete = auto_exit_on_complete

        self.state: PodState = PodState.PENDING
        self.prewarmed: bool = False
        self.draining: bool = False
        self.started_at: float = time.time()

        self._lock = asyncio.Lock()
        self._active_request: ActivatePodRequest | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._cancel_event: asyncio.Event | None = None
        self._force_stop: bool = False
        self._ws_connected = asyncio.Event()
        self._offer_received = asyncio.Event()
        self._active_session_done = asyncio.Event()
        self._active_session_done.set()
        self._smallwebrtc_handler: Any = None
        self._smallwebrtc_pc_id: str | None = None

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
        async with self._lock:
            if not self.prewarmed:
                raise HTTPException(status_code=503, detail="Pod is still prewarming")
            if self.draining:
                raise HTTPException(status_code=409, detail="Pod is draining")
            if self.state != PodState.WARM:
                raise HTTPException(
                    status_code=409,
                    detail=f"Pod is not warm (current state: {self.state})",
                )

            self.state = PodState.ACTIVE
            self._active_request = req
            self._cancel_event = asyncio.Event()
            self._force_stop = False
            self._ws_connected.clear()
            self._offer_received.clear()
            self._active_session_done.clear()

            if req.transport in (
                TransportType.LIVEKIT,
                TransportType.DAILY,
                TransportType.SIP,
                TransportType.MOQ,
            ):
                runner_args = self._build_outbound_args(req)
                self._active_task = asyncio.create_task(
                    self._run_session_wrapper(req, runner_args),
                    name=f"session-{req.sessionId}",
                )

            return {
                "accepted": True,
                "sessionId": req.sessionId,
                "podName": self.pod_name,
                "transport": req.transport,
            }

    def _build_outbound_args(self, req: ActivatePodRequest) -> RunnerArguments:
        assert self._cancel_event is not None
        if req.transport == TransportType.LIVEKIT:
            return LiveKitRunnerArguments(
                session_id=req.sessionId,
                body=req.body,
                idle_timeout_seconds=req.idleTimeoutSeconds,
                cancel_event=self._cancel_event,
                url=req.livekitUrl or "",
                token=req.livekitToken or "",
                room_name=req.roomName or "",
            )
        if req.transport == TransportType.DAILY:
            return DailyRunnerArguments(
                session_id=req.sessionId,
                body=req.body,
                idle_timeout_seconds=req.idleTimeoutSeconds,
                cancel_event=self._cancel_event,
                room_url=req.dailyRoom or "",
                token=req.dailyToken,
            )
        if req.transport == TransportType.SIP:
            sip_password = (
                req.sipPassword if req.sipPassword is not None else os.getenv("SIP_PASS", "")
            )
            return SIPRunnerArguments(
                session_id=req.sessionId,
                body=req.body,
                idle_timeout_seconds=req.idleTimeoutSeconds,
                cancel_event=self._cancel_event,
                user=req.sipUser or os.getenv("SIP_USER", "pipecat"),
                domain=req.sipDomain or os.getenv("SIP_DOMAIN", ""),
                password=sip_password,
                transport=(req.sipTransport or os.getenv("SIP_TRANSPORT", "udp")).lower(),
                dialout_uri=req.sipDialoutUri,
            )
        if req.transport == TransportType.MOQ:
            return MOQRunnerArguments(
                session_id=req.sessionId,
                body=req.body,
                idle_timeout_seconds=req.idleTimeoutSeconds,
                cancel_event=self._cancel_event,
                relay_url=req.moqRelayUrl,
                namespace=req.moqNamespace or f"pipecat-{req.sessionId[:12]}",
                participant_id=req.moqParticipantId or "bot",
                peer_id=req.moqPeerId or "user",
                verify_ssl=req.moqVerifySsl,
                serve=req.moqServe,
            )
        raise ValueError(f"Unsupported outbound transport: {req.transport}")

    async def handle_websocket(self, websocket: WebSocket, session_id: str) -> None:
        """Accept Gateway-proxied WebSocket and execute `bot(WebSocketRunnerArguments)`."""
        req = self._active_request
        if self.state != PodState.ACTIVE or req is None or req.sessionId != session_id:
            await websocket.close(code=1008, reason="Unknown or inactive session")
            return

        await websocket.accept()
        self._ws_connected.set()
        assert self._cancel_event is not None
        parsed_call_data = CallData.model_validate(req.callData) if req.callData else None
        runner_args = WebSocketRunnerArguments(
            websocket=websocket,
            transport_type=req.telephonyProvider or "websocket",
            session_id=req.sessionId,
            body=req.body,
            call_data=parsed_call_data,
            idle_timeout_seconds=req.idleTimeoutSeconds,
            cancel_event=self._cancel_event,
        )
        await self._run_session_wrapper(req, runner_args)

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
        req = self._active_request
        if self.state != PodState.ACTIVE or req is None:
            raise HTTPException(status_code=409, detail="No active SmallWebRTC session")
        if req.transport != TransportType.SMALLWEBRTC:
            raise HTTPException(status_code=400, detail="Active session is not SmallWebRTC")

        assert self._cancel_event is not None
        sdp_str = str(offer.get("sdp", ""))
        offer_type = str(offer.get("type", "offer"))
        pc_id = offer.get("pc_id") or offer.get("pcId")
        restart_pc = offer.get("restart_pc") or offer.get("restartPc")

        # Prefer real Pipecat SmallWebRTCRequestHandler (aiortc) whenever installed
        try:
            from pipecat.transports.smallwebrtc.request_handler import (
                ConnectionMode,
                SmallWebRTCRequest,
                SmallWebRTCRequestHandler,
            )

            has_pipecat_webrtc = True
        except ImportError:
            has_pipecat_webrtc = False

        if has_pipecat_webrtc and sdp_str.strip().startswith("v="):
            if self._smallwebrtc_handler is None:
                ice_servers = self._build_ice_servers(req.iceServers)
                self._smallwebrtc_handler = SmallWebRTCRequestHandler(
                    ice_servers=ice_servers or None,
                    connection_mode=ConnectionMode.SINGLE,
                )

            async def _on_connection(webrtc_connection: Any) -> None:
                runner_args = SmallWebRTCRunnerArguments(
                    session_id=req.sessionId,
                    body=req.body,
                    idle_timeout_seconds=req.idleTimeoutSeconds,
                    cancel_event=self._cancel_event,
                    webrtc_connection=webrtc_connection,
                    offer_sdp=sdp_str,
                    offer_type=offer_type,
                    ice_servers=req.iceServers or [],
                )
                self._offer_received.set()
                self._active_task = asyncio.create_task(
                    self._run_session_wrapper(req, runner_args),
                    name=f"session-{req.sessionId}",
                )

            sw_req = SmallWebRTCRequest(
                sdp=sdp_str,
                type=offer_type,
                pc_id=str(pc_id) if pc_id else None,
                restart_pc=bool(restart_pc) if restart_pc is not None else None,
                request_data=offer.get("request_data") or offer.get("requestData"),
            )
            answer = await self._smallwebrtc_handler.handle_web_request(sw_req, _on_connection)
            if not answer:
                raise HTTPException(status_code=500, detail="SmallWebRTC produced no SDP answer")
            if isinstance(answer, dict) and answer.get("pc_id"):
                self._smallwebrtc_pc_id = str(answer["pc_id"])
            return answer

        # Fallback when pipecat-ai[webrtc] is not installed
        loop = asyncio.get_running_loop()
        answer_future: asyncio.Future[dict[str, Any]] = loop.create_future()
        runner_args = SmallWebRTCRunnerArguments(
            session_id=req.sessionId,
            body=req.body,
            idle_timeout_seconds=req.idleTimeoutSeconds,
            cancel_event=self._cancel_event,
            offer_sdp=sdp_str,
            offer_type=offer_type,
            ice_servers=req.iceServers or [],
            answer_future=answer_future,
        )
        self._offer_received.set()
        self._active_task = asyncio.create_task(
            self._run_session_wrapper(req, runner_args),
            name=f"session-{req.sessionId}",
        )
        try:
            return await asyncio.wait_for(answer_future, timeout=30.0)
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Timed out waiting for SDP answer") from exc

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

    async def stop_active_session(self, reason: str = "stopped_by_gateway") -> dict[str, Any]:
        """Gracefully signal the running bot pipeline to end, cancelling if it stalls."""
        self._force_stop = True
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._active_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except TimeoutError:
                logger.warning(
                    "Pod %s active session did not exit within 5s on /stop; cancelling task",
                    self.pod_name,
                )
                task.cancel()
                with suppress(TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except asyncio.CancelledError:
                pass
        return {"stopped": True, "reason": reason}

    async def begin_drain(self) -> None:
        """Mark pod as draining; wait for active calls unless force-stopped."""
        self.draining = True
        if self.state == PodState.ACTIVE:
            if self._force_stop or (self._cancel_event is not None and self._cancel_event.is_set()):
                logger.info(
                    "Pod %s shutting down after explicit stop; cancelling any remaining task",
                    self.pod_name,
                )
                task = self._active_task
                if task is not None and not task.done():
                    task.cancel()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._active_session_done.wait(), timeout=5.0)
            else:
                self.state = PodState.DRAINING
                logger.info(
                    "Pod %s entering DRAINING state, waiting for active call...", self.pod_name
                )
                await self._active_session_done.wait()
        self.state = PodState.TERMINATED

    async def _run_session_wrapper(
        self, req: ActivatePodRequest, runner_args: RunnerArguments
    ) -> None:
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
        )
        runner_args.timeline = collector
        collector.start()
        try:
            await asyncio.wait_for(
                self.bot_fn(runner_args),
                timeout=float(req.maxDurationSeconds),
            )
        except TimeoutError:
            status = "timeout"
            exit_reason = f"Exceeded maxDurationSeconds ({req.maxDurationSeconds}s)"
            logger.warning("Session %s timed out after %ss", req.sessionId, req.maxDurationSeconds)
        except asyncio.CancelledError:
            status = "cancelled"
            exit_reason = "Session cancelled"
        except WebSocketDisconnect:
            status = "completed"
            exit_reason = "WebSocket client disconnected"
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
            if self._smallwebrtc_handler is not None:
                with suppress(Exception):
                    await self._smallwebrtc_handler.close()
                self._smallwebrtc_handler = None
            self._smallwebrtc_pc_id = None
            with suppress(Exception):
                await collector.close()
            await self._notify_gateway_complete(
                req, status, exit_reason, metrics=collector.summary_metrics()
            )
            async with self._lock:
                self._active_request = None
                self._active_task = None
                self._cancel_event = None
                if self.draining or self.reuse_policy == ReusePolicy.NEVER:
                    self.state = PodState.TERMINATED
                else:
                    self.state = PodState.WARM
                self._active_session_done.set()

            if self.state == PodState.TERMINATED and self.auto_exit_on_complete:
                logger.info(
                    "Session %s finished (reusePolicy=%s); terminating pod cleanly",
                    req.sessionId,
                    self.reuse_policy,
                )
                asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)

    async def _notify_gateway_complete(
        self,
        req: ActivatePodRequest,
        status: str,
        exit_reason: str | None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        if not req.gatewayCallbackUrl:
            return
        payload = SessionCompletionRequest(
            podName=self.pod_name,
            status=status,
            exitReason=exit_reason,
            metrics=metrics or {},
        )
        raw_body = payload.model_dump_json().encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if req.callbackToken:
            headers["X-Pipecat-Callback-Token"] = req.callbackToken
        if self.callback_key:
            cb_path = urlparse(req.gatewayCallbackUrl).path
            headers.update(
                sign_internal_request(self.callback_key, raw_body, method="POST", path=cb_path)
            )
        try:
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                await client.post(req.gatewayCallbackUrl, content=raw_body, headers=headers)
        except Exception:
            logger.warning(
                "Failed to report session %s completion to %s",
                req.sessionId,
                req.gatewayCallbackUrl,
                exc_info=True,
            )


def _format_whip_ice_link_headers(ice_servers: list[dict[str, Any]] | None) -> list[str]:
    """Format ICE servers as RFC 9725 §4.4 Link headers for WHIP clients."""
    links: list[str] = []
    for entry in ice_servers or []:
        raw_urls = entry.get("urls")
        urls = [raw_urls] if isinstance(raw_urls, str) else list(raw_urls or [])
        username = entry.get("username")
        credential = entry.get("credential")
        for url in urls:
            u = str(url).strip()
            if not u:
                continue
            parts = [f"<{u}>", 'rel="ice-server"']
            if username:
                safe_u = str(username).replace('"', '\\"')
                parts.append(f'username="{safe_u}"')
            if credential:
                safe_c = str(credential).replace('"', '\\"')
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
# endpoints (/activate, /stop) which carry their own authentication.
_PUBLIC_RUNNER_PATHS = frozenset(
    {"/healthz/live", "/healthz/ready", "/status", "/activate", "/stop"}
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
        if scope["type"] not in ("http", "websocket") or scope.get("path") in _PUBLIC_RUNNER_PATHS:
            await self.app(scope, receive, send)
            return
        presented = ""
        for name, value in scope.get("headers") or []:
            if name == b"x-pipecat-session-token":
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
) -> FastAPI:
    """Build the FastAPI application exposing runner health, activation, and transport routes."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await runner.run_prewarm()
        yield
        await runner.begin_drain()

    # No interactive docs: they are HTML+script served through the session proxy (C3).
    app = FastAPI(
        title="pipecat-k8s-runner",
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
        if runner.prewarmed and runner.state in (PodState.WARM, PodState.ACTIVE):
            return JSONResponse({"status": "ready", "state": runner.state}, status_code=200)
        return JSONResponse({"status": "not_ready", "state": runner.state}, status_code=503)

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
            if os.getenv("PIPECAT_RUNNER_INSECURE_DEV", "false").lower() == "true":
                return
            # Fail closed (M3): no key means no gateway can be authenticated.
            raise HTTPException(
                status_code=503, detail="Runner command key is not configured"
            )
        body = await request.body()
        nonce_hdr = request.headers.get("X-Pipecat-Nonce")
        ok = verify_internal_request(
            secret=runner.command_key,
            body=body,
            timestamp_header=request.headers.get("X-Pipecat-Timestamp"),
            signature_header=request.headers.get("X-Pipecat-Signature"),
            method=request.method,
            path=request.url.path,
            nonce_header=nonce_hdr,
            version_header=request.headers.get("X-Pipecat-Sig-Version"),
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
            seen_nonces[nonce_hdr] = now + 90.0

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

    @app.websocket("/ws/{session_id}")
    async def ws_endpoint(websocket: WebSocket, session_id: str) -> None:
        await runner.handle_websocket(websocket, session_id)

    def _build_whip_sdp_response(answer: dict[str, Any]) -> Response:
        pc_id = str(answer.get("pc_id") or runner._smallwebrtc_pc_id or "default")
        resp = Response(
            content=str(answer.get("sdp", "")),
            status_code=201,
            media_type="application/sdp",
            headers={
                "Location": f"/api/whip/{quote(pc_id, safe='')}",
                "ETag": f'"{pc_id}"',
                "Accept-Patch": "application/trickle-ice-sdpfrag",
            },
        )
        ice_servers = runner._active_request.iceServers if runner._active_request else []
        for link in _format_whip_ice_link_headers(ice_servers):
            resp.headers.append("Link", link)
        return resp

    @app.post("/api/offer")
    async def smallwebrtc_offer(request: Request) -> Response:
        content_type = (request.headers.get("content-type") or "").lower()
        if content_type.startswith("application/sdp"):
            raw_sdp = (await request.body()).decode("utf-8", errors="replace")
            answer = await runner.handle_smallwebrtc_offer({"sdp": raw_sdp, "type": "offer"})
            return _build_whip_sdp_response(answer)
        offer = await request.json()
        answer = await runner.handle_smallwebrtc_offer(offer)
        return JSONResponse(answer)

    @app.patch("/api/offer")
    async def smallwebrtc_patch(request: Request) -> Response:
        content_type = (request.headers.get("content-type") or "").lower()
        if content_type.startswith("application/trickle-ice-sdpfrag"):
            raw_frag = (await request.body()).decode("utf-8", errors="replace")
            if_match = (request.headers.get("if-match") or "").strip().strip('"')
            pc_id = if_match if if_match and if_match != "*" else (runner._smallwebrtc_pc_id or "")
            candidates = _parse_trickle_ice_sdpfrag(raw_frag)
            await runner.handle_smallwebrtc_patch({"pc_id": pc_id, "candidates": candidates})
            return Response(status_code=204)
        patch = await request.json()
        return JSONResponse(await runner.handle_smallwebrtc_patch(patch))

    @app.post("/api/whip")
    async def whip_offer(request: Request) -> Response:
        """RFC 9725 WHIP ingress endpoint accepting raw application/sdp or JSON offers."""
        content_type = (request.headers.get("content-type") or "").lower()
        if content_type.startswith("application/json"):
            offer = await request.json()
            answer = await runner.handle_smallwebrtc_offer(offer)
            return JSONResponse(answer)
        raw_sdp = (await request.body()).decode("utf-8", errors="replace")
        answer = await runner.handle_smallwebrtc_offer({"sdp": raw_sdp, "type": "offer"})
        return _build_whip_sdp_response(answer)

    @app.patch("/api/whip")
    @app.patch("/api/whip/{pc_id}")
    async def whip_patch(request: Request, pc_id: str | None = None) -> Response:
        """RFC 9725 / RFC 8840 WHIP trickle ICE endpoint."""
        content_type = (request.headers.get("content-type") or "").lower()
        if content_type.startswith("application/json"):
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

    @app.delete("/api/whip")
    @app.delete("/api/whip/{pc_id}")
    async def whip_delete(pc_id: str | None = None) -> dict[str, Any]:
        """RFC 9725 WHIP session teardown endpoint."""
        return await runner.stop_active_session(reason="whip_delete")

    if register_routes_fn is not None:
        register_routes_fn(app)

    return app
