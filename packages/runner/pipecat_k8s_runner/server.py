"""FastAPI runner server for pod pre-warming, activation, WS handoff, and graceful drain."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pipecat_k8s_common.auth import sign_internal_request, verify_internal_request
from pipecat_k8s_common.constants import PodState, ReusePolicy, TransportType
from pipecat_k8s_common.models import ActivatePodRequest, SessionCompletionRequest

from pipecat_k8s_runner.types import (
    CallData,
    DailyRunnerArguments,
    LiveKitRunnerArguments,
    RunnerArguments,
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
        self.internal_auth_secret = os.getenv("PIPECAT_INTERNAL_AUTH_SECRET", "")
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
        self._ws_connected = asyncio.Event()
        self._offer_received = asyncio.Event()
        self._active_session_done = asyncio.Event()
        self._active_session_done.set()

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
            self._ws_connected.clear()
            self._offer_received.clear()
            self._active_session_done.clear()

            if req.transport in (TransportType.LIVEKIT, TransportType.DAILY):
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

    async def handle_smallwebrtc_offer(self, offer: dict[str, Any]) -> dict[str, Any]:
        """Accept SDP offer for SmallWebRTC, invoke bot, and return SDP answer."""
        req = self._active_request
        if self.state != PodState.ACTIVE or req is None:
            raise HTTPException(status_code=409, detail="No active SmallWebRTC session")
        if req.transport != TransportType.SMALLWEBRTC:
            raise HTTPException(status_code=400, detail="Active session is not SmallWebRTC")

        loop = asyncio.get_running_loop()
        answer_future: asyncio.Future[dict[str, Any]] = loop.create_future()
        assert self._cancel_event is not None
        runner_args = SmallWebRTCRunnerArguments(
            session_id=req.sessionId,
            body=req.body,
            idle_timeout_seconds=req.idleTimeoutSeconds,
            cancel_event=self._cancel_event,
            offer_sdp=str(offer.get("sdp", "")),
            offer_type=str(offer.get("type", "offer")),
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

    async def stop_active_session(self, reason: str = "stopped_by_gateway") -> dict[str, Any]:
        """Gracefully signal the running bot pipeline to end."""
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._active_task is not None and not self._active_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._active_task), timeout=10.0)
            except TimeoutError:
                self._active_task.cancel()
        return {"stopped": True, "reason": reason}

    async def begin_drain(self) -> None:
        """Mark pod as draining; wait for any active call to complete gracefully."""
        self.draining = True
        if self.state == PodState.ACTIVE:
            self.state = PodState.DRAINING
            logger.info("Pod %s entering DRAINING state, waiting for active call...", self.pod_name)
            await self._active_session_done.wait()
        self.state = PodState.TERMINATED

    async def _run_session_wrapper(
        self, req: ActivatePodRequest, runner_args: RunnerArguments
    ) -> None:
        status = "completed"
        exit_reason: str | None = None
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
            logger.exception("Session %s failed with error", req.sessionId)
        finally:
            await self._notify_gateway_complete(req, status, exit_reason)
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
        self, req: ActivatePodRequest, status: str, exit_reason: str | None
    ) -> None:
        if not req.gatewayCallbackUrl:
            return
        payload = SessionCompletionRequest(
            podName=self.pod_name,
            status=status,
            exitReason=exit_reason,
        )
        raw_body = payload.model_dump_json().encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if req.callbackToken:
            headers["X-Pipecat-Callback-Token"] = req.callbackToken
        if self.internal_auth_secret:
            cb_path = urlparse(req.gatewayCallbackUrl).path
            headers.update(
                sign_internal_request(
                    self.internal_auth_secret, raw_body, method="POST", path=cb_path
                )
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

    app = FastAPI(title="pipecat-k8s-runner", lifespan=lifespan)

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
        return {
            "podName": runner.pod_name,
            "state": runner.state,
            "prewarmed": runner.prewarmed,
            "draining": runner.draining,
            "sessionId": runner._active_request.sessionId if runner._active_request else None,
            "uptimeSeconds": round(time.time() - runner.started_at, 2),
        }

    seen_nonces: dict[str, float] = {}

    async def _verify_internal(request: Request) -> None:
        if not runner.internal_auth_secret:
            if os.getenv("PIPECAT_REQUIRE_INTERNAL_AUTH", "false").lower() == "true":
                raise HTTPException(
                    status_code=500, detail="Internal authentication secret is not configured"
                )
            return
        body = await request.body()
        nonce_hdr = request.headers.get("X-Pipecat-Nonce")
        ok = verify_internal_request(
            secret=runner.internal_auth_secret,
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
    async def activate(req: ActivatePodRequest, request: Request) -> dict[str, Any]:
        await _verify_internal(request)
        return await runner.activate(req)

    @app.post("/stop")
    async def stop(request: Request) -> dict[str, Any]:
        await _verify_internal(request)
        return await runner.stop_active_session()

    @app.websocket("/ws/{session_id}")
    async def ws_endpoint(websocket: WebSocket, session_id: str) -> None:
        await runner.handle_websocket(websocket, session_id)

    @app.post("/api/offer")
    async def smallwebrtc_offer(offer: dict[str, Any]) -> dict[str, Any]:
        return await runner.handle_smallwebrtc_offer(offer)

    if register_routes_fn is not None:
        register_routes_fn(app)

    return app
