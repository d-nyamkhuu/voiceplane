"""FastAPI application factory for the Voiceplane Session Gateway & Control Plane."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from kubernetes_asyncio.client.exceptions import ApiException
from prometheus_client import start_http_server
from redis.asyncio import BlockingConnectionPool, Redis
from voiceplane_common.constants import RUNNER_MAX_DURATION_WINDOW_SECONDS

from voiceplane_gateway.auth_service import SECURE_SESSION_COOKIE_NAME, SESSION_COOKIE_NAME
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.context import GatewayContext, new_runner_http_client
from voiceplane_gateway.csrf import CookieOriginCheckMiddleware
from voiceplane_gateway.db import SessionStore, resolve_database_url
from voiceplane_gateway.drain import clear_draining, is_draining
from voiceplane_gateway.k8s_client import (
    AgentNotFoundError,
    AgentSpecConflictError,
    K8sControlPlane,
    SecretRollError,
)
from voiceplane_gateway.log_redaction import install_query_string_redaction
from voiceplane_gateway.pod_cache import PodCache
from voiceplane_gateway.pool_manager import ColdStartCapacityError, PoolManager
from voiceplane_gateway.recording_storage import RecordingStorage, build_recording_storage
from voiceplane_gateway.routes import (
    audit,
    auth,
    internal,
    private,
    projects_webhooks,
    providers,
    public,
    scim,
)
from voiceplane_gateway.session_lifecycle import (
    finish_session,
    finish_session_of_lost_pod,
    release_stale_session_pods,
)
from voiceplane_gateway.transports import websocket as websocket_transport
from voiceplane_gateway.transports.daily import DailyProvisioner
from voiceplane_gateway.transports.livekit import LiveKitProvisioner
from voiceplane_gateway.webhooks import run_webhook_worker

logger = logging.getLogger("voiceplane_gateway")

_RETENTION_SWEEP_SECONDS = 3600
_RETENTION_LOCK_KEY = "voiceplane:lock:retention-sweep"
_USAGE_RECONCILE_SECONDS = 3600
_USAGE_RECONCILE_LOCK_KEY = "voiceplane:lock:org-usage-reconcile"
_USAGE_RECONCILE_LOCK_TTL_SECONDS = max(60, _USAGE_RECONCILE_SECONDS - 60)
_REAPER_LOCK_KEY = "voiceplane:lock:session-reaper"
_REAPER_PAGE_SIZE = 500
_REAPER_MAX_PAGES = 40
_MAX_SESSION_HARD_CAP_SECONDS = 14400


def _aware_utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


# One sweep stops starting new batches after this long and is hard-stopped before the
# lock expires, so two replicas never sweep at once (the lock TTL also throttles to hourly).
_RETENTION_LOCK_TTL_SECONDS = max(60, _RETENTION_SWEEP_SECONDS - 60)
_RETENTION_SOFT_BUDGET_SECONDS = _RETENTION_LOCK_TTL_SECONDS - 540
_RETENTION_HARD_BUDGET_SECONDS = _RETENTION_LOCK_TTL_SECONDS - 120
_RECORDING_PAGE_SIZE = 500
_RECORDING_DELETE_CONCURRENCY = 16


async def _purge_expired_recordings(
    ctx: GatewayContext, cutoff: datetime, *, deadline: float | None
) -> int:
    """Delete expired recording objects first, then only the rows whose object is gone.

    An object-store failure leaves its row in place for the next sweep instead of
    orphaning the object. Pages are keyset-ordered, so a row whose delete keeps failing is
    not re-selected within a sweep. Object deletes run with bounded concurrency.
    """
    db = ctx.sessions
    storage = ctx.recordings
    loop = asyncio.get_running_loop()
    sem = asyncio.Semaphore(_RECORDING_DELETE_CONCURRENCY)
    after: str | None = None
    deleted = 0
    failed = 0

    async def delete_object(uri: str) -> bool:
        async with sem:
            try:
                await storage.delete(uri)  # type: ignore[union-attr]
                return True  # deleted, or already gone
            except Exception:
                logger.warning("Failed to delete expired recording object %s", uri)
                return False

    while deadline is None or loop.time() < deadline:
        page = await db.list_expired_recordings(cutoff, after=after, limit=_RECORDING_PAGE_SIZE)
        if not page:
            break
        after = page[-1][0]
        removable = [sid for sid, uri in page if not uri]
        with_objects = [(sid, uri) for sid, uri in page if uri]
        if with_objects and storage is None:
            # No storage backend configured: the objects cannot be reached from here, so the
            # rows are dropped as before rather than kept forever.
            logger.warning(
                "Recording storage is not configured; dropping %d expired recording rows "
                "without deleting their objects",
                len(with_objects),
            )
            removable.extend(sid for sid, _ in with_objects)
        elif with_objects:
            results = await asyncio.gather(*(delete_object(uri) for _, uri in with_objects))
            for (sid, _uri), ok in zip(with_objects, results, strict=True):
                if ok:
                    removable.append(sid)
                else:
                    failed += 1
        deleted += await db.delete_session_recording_rows(removable)
        if len(page) < _RECORDING_PAGE_SIZE:
            break
    if failed:
        logger.warning("Kept %d expired recording rows whose object delete failed", failed)
    return deleted


async def run_retention_sweep_once(
    ctx: GatewayContext, *, budget_seconds: float | None = None
) -> dict[str, int]:
    """Run one retention pass across timelines, external recordings, and operational tables.

    Every purge deletes in committed batches (``retention_delete_batch_size`` rows) and stops
    starting new batches once ``budget_seconds`` have passed; the next sweep picks up where
    this one stopped. Time-partitioning these tables (so retention can drop partitions) is
    not done here.
    """
    cfg = ctx.settings
    db = ctx.sessions
    now = datetime.now(UTC)
    stats: dict[str, int] = {}
    loop = asyncio.get_running_loop()
    budget = _RETENTION_SOFT_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    # The purges compare against time.monotonic(); the recording loop against loop.time().
    import time as _time

    mono_deadline = _time.monotonic() + budget
    loop_deadline = loop.time() + budget
    batch = cfg.retention_delete_batch_size

    if cfg.session_event_retention_days > 0:
        cutoff = now - timedelta(days=cfg.session_event_retention_days)
        stats["session_events"] = await db.purge_session_events(
            cutoff, batch_size=batch, deadline=mono_deadline
        )
        stats["session_recordings"] = await _purge_expired_recordings(
            ctx, cutoff, deadline=loop_deadline
        )

    if cfg.webhook_delivery_retention_days > 0:
        wh_cutoff = now - timedelta(days=cfg.webhook_delivery_retention_days)
        stats["webhook_deliveries"] = await db.purge_webhook_deliveries(
            wh_cutoff, batch_size=batch, deadline=mono_deadline
        )

    if cfg.session_retention_days > 0:
        sess_cutoff = now - timedelta(days=cfg.session_retention_days)
        stats["sessions"] = await db.purge_old_sessions(
            sess_cutoff, batch_size=batch, deadline=mono_deadline
        )

    if cfg.audit_log_retention_days > 0:
        audit_cutoff = now - timedelta(days=cfg.audit_log_retention_days)
        stats["audit_logs"] = await db.purge_audit_logs(
            audit_cutoff, batch_size=batch, deadline=mono_deadline
        )

    if cfg.agent_revision_retention_count > 0:
        stats["agent_revisions"] = await db.prune_agent_revisions(
            keep_latest=cfg.agent_revision_retention_count
        )

    if any(stats.values()):
        await db.incremental_vacuum()
        logger.info("Retention sweep pruned records: %s", stats)

    return stats


async def run_org_usage_reconcile_once(ctx: GatewayContext) -> int:
    """Reconcile current-month ``org_usage_monthly`` rollups from ``sessions``."""
    return await ctx.sessions.reconcile_org_usage(
        session_retention_days=ctx.settings.session_retention_days
    )


async def _reconcile_org_usage_loop(ctx: GatewayContext, *, startup_jitter: bool = True) -> None:
    """Periodic leader-locked monthly usage rollup reconciliation (independent of retention)."""
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.5, 15.0))
    while True:
        try:
            acquired = await ctx.redis.set(
                _USAGE_RECONCILE_LOCK_KEY, "1", nx=True, ex=_USAGE_RECONCILE_LOCK_TTL_SECONDS
            )
            if acquired:
                await run_org_usage_reconcile_once(ctx)
        except Exception:
            logger.warning("Monthly usage rollup reconciliation failed", exc_info=True)
        await asyncio.sleep(_USAGE_RECONCILE_SECONDS)


async def _purge_expired_timelines(ctx: GatewayContext, *, startup_jitter: bool = True) -> None:
    """Periodic retention sweep across call timelines, recordings, and operational tables.

    The sweep runs under a Redis lock whose TTL doubles as the hourly throttle; it is bounded
    (soft budget, then a hard timeout) well inside that TTL, so it can never overrun the lock
    and overlap another replica's sweep.
    """
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.1, 15.0))
    while True:
        try:
            acquired = await ctx.redis.set(
                _RETENTION_LOCK_KEY, "1", nx=True, ex=_RETENTION_LOCK_TTL_SECONDS
            )
            if acquired:
                await asyncio.wait_for(
                    run_retention_sweep_once(ctx), timeout=_RETENTION_HARD_BUDGET_SECONDS
                )
        except TimeoutError:
            logger.warning("Retention sweep hit its time limit; the next sweep continues")
        except Exception:
            logger.warning("Retention sweep failed", exc_info=True)
        await asyncio.sleep(_RETENTION_SWEEP_SECONDS)


_RBAC_REPAIR_LOCK_KEY = "voiceplane:lock:rbac-repair"


async def _refresh_role_bindings_once(ctx: GatewayContext) -> None:
    """Repair tenant RoleBindings in the background, once per rollout (not once per replica).

    It used to run serially inside the lifespan, so start-up time grew with the number of
    tenants under a fixed startup-probe budget.
    """
    try:
        acquired = await ctx.redis.set(_RBAC_REPAIR_LOCK_KEY, "1", nx=True, ex=600)
        if not acquired:
            return
        await ctx.k8s.refresh_tenant_role_bindings(ctx.settings)
    except Exception:  # noqa: BLE001 - a repair pass never takes the gateway down
        logger.warning("Could not refresh tenant RoleBindings", exc_info=True)


async def reap_orphaned_sessions_once(ctx: GatewayContext) -> int:
    """Close active DB sessions whose backing pod died, disappeared, or exceeded max duration."""
    now = datetime.now(UTC)
    grace = max(10, ctx.settings.session_reaper_grace_seconds)
    cutoff = now - timedelta(seconds=grace)
    # Page through every eligible session (not just the oldest 500), so orphans among newer
    # sessions are found even with many healthy long calls.
    active_sessions: list[Any] = []
    after: tuple[datetime, str] | None = None
    for _ in range(_REAPER_MAX_PAGES):
        page = await ctx.sessions.list_active_sessions(
            older_than=cutoff, limit=_REAPER_PAGE_SIZE, after=after
        )
        active_sessions.extend(page)
        if len(page) < _REAPER_PAGE_SIZE:
            break
        after = (page[-1].startedAt, page[-1].sessionId)
    if not active_sessions:
        return 0

    pods_by_ns: dict[str, dict[str, Any]] = {}
    if ctx.k8s.connected:
        for ns in {s.namespace for s in active_sessions}:
            try:
                pod_list = await ctx.k8s.list_pods(namespace=ns)
                pods_by_ns[ns] = {p.name: p for p in pod_list}
            except Exception:
                logger.warning("Session reaper could not list pods in %s", ns, exc_info=True)

    reaped = 0
    for session in active_sessions:
        age_s = (now - _aware_utc(session.startedAt)).total_seconds()
        meta = session.metadata or {}
        raw_max_dur = meta.get("maxDurationSeconds")
        max_dur = (
            int(raw_max_dur)
            if isinstance(raw_max_dur, (int, float)) and raw_max_dur > 0
            else _MAX_SESSION_HARD_CAP_SECONDS
        )
        reason: str | None = None
        # Past the runner's own timeout window, so its final flush is not cut short.
        if age_s > max_dur + RUNNER_MAX_DURATION_WINDOW_SECONDS + 5:
            reason = "session_max_duration_exceeded"
        elif session.namespace in pods_by_ns:
            pod = pods_by_ns[session.namespace].get(session.podName)
            if pod is None:
                reason = "orphaned_pod_missing"
            elif pod.phase in ("Failed", "Succeeded"):
                reason = f"orphaned_pod_{pod.phase.lower()}"
            elif pod.state in ("terminated", "warm"):
                reason = f"orphaned_pod_state_{pod.state}"
            elif pod.sessionId and pod.sessionId != session.sessionId:
                reason = "orphaned_pod_reassigned"

        if reason is None:
            continue

        try:
            closed = await finish_session(
                ctx,
                session,
                status="timeout" if reason == "session_max_duration_exceeded" else "error",
                exit_reason=reason,
                stop_runner=(reason == "session_max_duration_exceeded"),
                delete_livekit_room=True,
            )
            if closed is not None:
                reaped += 1
                logger.warning(
                    "Reaped orphaned active session %s (%s/%s, pod=%s, reason=%s)",
                    session.sessionId,
                    session.namespace,
                    session.agentName,
                    session.podName,
                    reason,
                )
        except Exception:
            logger.warning("Failed to reap orphaned session %s", session.sessionId, exc_info=True)
    return reaped


async def _reap_orphaned_sessions_loop(ctx: GatewayContext, *, startup_jitter: bool = True) -> None:
    """Periodically reconcile orphaned active DB sessions across HA replicas."""
    interval = max(10, ctx.settings.session_reaper_interval_seconds)
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.5, 10.0))
    while True:
        try:
            acquired = await ctx.redis.set(_REAPER_LOCK_KEY, "1", nx=True, ex=max(10, interval - 5))
            if acquired:
                await reap_orphaned_sessions_once(ctx)
                await release_stale_session_pods(
                    ctx, grace_seconds=max(10, ctx.settings.session_reaper_grace_seconds)
                )
        except Exception:
            logger.warning("Orphaned session reaper pass failed", exc_info=True)
        await asyncio.sleep(interval)


def _session_pod_lookup(db: SessionStore) -> Any:
    """(namespace, podName) of a session from its DB record, for pod-cache misses."""

    async def lookup(session_id: str) -> tuple[str, str] | None:
        record = await db.get_session(session_id)
        if record is None or not record.podName:
            return None
        return record.namespace, record.podName

    return lookup


def create_gateway_app(
    settings: GatewaySettings | None = None,
    redis_client: Redis | None = None,
    k8s_client: K8sControlPlane | None = None,
    session_store: SessionStore | None = None,
    recording_storage: RecordingStorage | None = None,
    enforce_security: bool | None = None,
) -> FastAPI:
    """Build the gateway app.

    ``enforce_security`` (default: on whenever settings come from the environment, i.e. a real
    deployment) refuses to start with empty, short or published secrets and serves Prometheus
    metrics on the separate ``metrics_port`` only.
    """
    cfg = settings or GatewaySettings()
    production = settings is None if enforce_security is None else enforce_security
    install_query_string_redaction()
    owns_redis = redis_client is None
    owns_k8s = k8s_client is None
    owns_db = session_store is None
    owns_recordings = recording_storage is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Remove any stale drain marker left on /tmp emptyDir by a probe-triggered restart.
        clear_draining()
        if production:
            cfg.enforce_security()
            if cfg.metrics_port > 0:
                # Separate, unrouted port: /metrics is never reachable through nginx/ingress.
                start_http_server(cfg.metrics_port)
        redis = redis_client or Redis.from_pool(
            BlockingConnectionPool.from_url(
                cfg.redis_url,
                decode_responses=True,
                username=cfg.redis_username or None,
                password=cfg.redis_password or None,
                max_connections=cfg.redis_max_connections,
                timeout=cfg.redis_pool_timeout_seconds,
                socket_timeout=cfg.redis_socket_timeout_seconds,
                socket_connect_timeout=5.0,
                socket_keepalive=True,
                health_check_interval=30,
            )
        )
        k8s = k8s_client or K8sControlPlane(
            default_namespace=cfg.agents_namespace,
            request_timeout=cfg.k8s_request_timeout_seconds,
        )
        if owns_k8s:
            await k8s.connect()
        db = session_store or SessionStore(
            resolve_database_url(cfg.database_url, cfg.database_password),
            pool_size=cfg.db_pool_size,
            max_overflow=cfg.db_max_overflow,
            stats_cache_seconds=cfg.db_stats_cache_seconds,
        )
        await db.init_db()
        recordings = recording_storage or build_recording_storage(cfg)
        if cfg.local_auth_enabled:
            bootstrap_password = cfg.admin_password
            generated = not bootstrap_password
            if generated:
                bootstrap_password = secrets.token_urlsafe(18)
            created = await db.ensure_bootstrap_admin(
                email=cfg.admin_email, password=bootstrap_password, name=cfg.admin_name
            )
            if created is not None and generated:
                # Shown once; VOICEPLANE_ADMIN_PASSWORD (the chart generates one) avoids this.
                logger.warning(
                    "Bootstrap admin %s created with generated password: %s",
                    cfg.admin_email,
                    bootstrap_password,
                )

        # The warm pool's only record is the pod labels; this replica watches them.
        pod_cache = PodCache(k8s)
        app.state.ctx = GatewayContext(
            settings=cfg,
            redis=redis,
            k8s=k8s,
            pool=PoolManager(
                k8s=k8s,
                cache=pod_cache,
                session_pod_lookup=_session_pod_lookup(db),
                max_cold_start_waiters=cfg.max_cold_start_waiters,
            ),
            sessions=db,
            recordings=recordings,
            livekit=(
                LiveKitProvisioner(
                    client_url=cfg.livekit_url,
                    internal_url=cfg.livekit_internal_url,
                    api_key=cfg.livekit_api_key,
                    api_secret=cfg.livekit_api_secret,
                )
                if cfg.livekit_enabled
                else None
            ),
            daily=DailyProvisioner(api_key=cfg.daily_api_key, api_url=cfg.daily_api_url),
            runner_http=new_runner_http_client(),
        )
        lost_pod_tasks: set[asyncio.Task[Any]] = set()

        def _on_call_pod_lost(pod: Any, reason: str) -> None:
            task = asyncio.create_task(
                finish_session_of_lost_pod(app.state.ctx, pod, reason),
                name=f"voiceplane-lost-pod-{pod.name}",
            )
            lost_pod_tasks.add(task)

            def _done(t: asyncio.Task[Any]) -> None:
                lost_pod_tasks.discard(t)
                if not t.cancelled() and t.exception() is not None:
                    logger.warning(
                        "Ending the session of lost pod %s failed: %s", pod.name, t.exception()
                    )

            task.add_done_callback(_done)

        pod_cache.on_call_pod_lost = _on_call_pod_lost
        has_retention = any(
            (
                cfg.session_event_retention_days > 0,
                cfg.webhook_delivery_retention_days > 0,
                cfg.session_retention_days > 0,
                cfg.audit_log_retention_days > 0,
                cfg.agent_revision_retention_count > 0,
            )
        )
        retention_task = (
            asyncio.create_task(
                _purge_expired_timelines(app.state.ctx), name="voiceplane-retention-sweep"
            )
            if has_retention
            else None
        )
        usage_reconcile_task = asyncio.create_task(
            _reconcile_org_usage_loop(app.state.ctx), name="voiceplane-usage-reconcile"
        )
        rbac_task = (
            asyncio.create_task(
                _refresh_role_bindings_once(app.state.ctx), name="voiceplane-rbac-repair"
            )
            if owns_k8s
            else None
        )
        pod_cache_task = (
            asyncio.create_task(pod_cache.run(), name="voiceplane-pod-cache")
            if k8s.connected
            else None
        )
        reaper_task = (
            asyncio.create_task(
                _reap_orphaned_sessions_loop(app.state.ctx), name="voiceplane-session-reaper"
            )
            if cfg.session_reaper_interval_seconds > 0
            else None
        )
        webhook_task = (
            asyncio.create_task(run_webhook_worker(app.state.ctx), name="voiceplane-webhook-worker")
            if cfg.webhook_worker_enabled
            else None
        )
        yield
        for bg_task in (
            webhook_task,
            reaper_task,
            usage_reconcile_task,
            retention_task,
            rbac_task,
            pod_cache_task,
        ):
            if bg_task is not None:
                bg_task.cancel()
                with suppress(asyncio.CancelledError):
                    await bg_task
        # Each close runs on its own, so one failing client doesn't leak the others.
        for owned, close in (
            (True, app.state.ctx.runner_http.aclose),
            (owns_recordings, recordings.close),
            (owns_redis, redis.aclose),
            (owns_k8s, k8s.close),
            (owns_db, db.close),
        ):
            if owned:
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    logger.warning("Closing a gateway client failed", exc_info=True)

    docs_on = cfg.docs_enabled()
    app = FastAPI(
        title="Voiceplane Gateway",
        version="0.2.0",
        description=(
            "Self-hosted Kubernetes Session Gateway & Control Plane for Real-Time Voice AI Agents"
        ),
        lifespan=lifespan,
        docs_url="/docs" if docs_on else None,
        redoc_url="/redoc" if docs_on else None,
        openapi_url="/openapi.json" if docs_on else None,
        # Never parse a body without a JSON Content-Type as JSON (no preflight-free CSRF).
        strict_content_type=True,
    )

    origins = cfg.parsed_cors_origins()
    has_wildcard = "*" in origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=not has_wildcard,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Requested-With", "If-Match"],
        expose_headers=["X-Next-Cursor"],
    )
    # Cookie-authenticated writes must come from this origin. Added after CORS so it runs
    # first; preflight OPTIONS requests are not affected.
    app.add_middleware(
        CookieOriginCheckMiddleware,
        cookie_names=(SESSION_COOKIE_NAME, SECURE_SESSION_COOKIE_NAME),
        trusted_origins=origins,
    )

    app.include_router(auth.router)
    app.include_router(scim.router)
    app.include_router(audit.router)
    app.include_router(projects_webhooks.router)
    app.include_router(providers.router)
    app.include_router(public.router)
    app.include_router(private.router)
    app.include_router(internal.router)

    @app.exception_handler(HTTPException)
    async def voiceplane_http_exception_handler(
        _request: Request, exc: HTTPException
    ) -> JSONResponse:
        msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content={
                "detail": exc.detail,
                "error": msg,
                "code": f"VP-{exc.status_code}",
                "status": str(exc.status_code),
            },
        )

    def _error(status: int, detail: Any, headers: dict[str, str] | None = None) -> JSONResponse:
        msg = detail if isinstance(detail, str) else str(detail)
        return JSONResponse(
            status_code=status,
            headers=headers,
            content={"detail": detail, "error": msg, "code": f"VP-{status}", "status": str(status)},
        )

    @app.exception_handler(ApiException)
    async def voiceplane_k8s_exception_handler(
        _request: Request, exc: ApiException
    ) -> JSONResponse:
        # Kubernetes API errors are not the client's 500: a conflict is a conflict, a CEL or
        # schema rejection is a bad request, RBAC denial is forbidden, the rest is upstream.
        mapped = {409: 409, 422: 400, 400: 400, 403: 403, 404: 404}.get(exc.status or 0, 502)
        reason = exc.reason or "Kubernetes API error"
        logger.warning("Kubernetes API error %s mapped to %s: %s", exc.status, mapped, reason)
        return _error(mapped, f"Kubernetes API rejected the request ({exc.status}): {reason}")

    @app.exception_handler(ColdStartCapacityError)
    async def voiceplane_cold_start_capacity_handler(
        _request: Request, exc: ColdStartCapacityError
    ) -> JSONResponse:
        return _error(503, str(exc), headers={"Retry-After": "5"})

    @app.exception_handler(AgentSpecConflictError)
    async def voiceplane_spec_conflict_handler(
        _request: Request, exc: AgentSpecConflictError
    ) -> JSONResponse:
        return _error(409, str(exc))

    @app.exception_handler(AgentNotFoundError)
    async def voiceplane_agent_missing_handler(
        _request: Request, exc: AgentNotFoundError
    ) -> JSONResponse:
        return _error(404, str(exc))

    @app.exception_handler(SecretRollError)
    async def voiceplane_secret_roll_handler(
        _request: Request, exc: SecretRollError
    ) -> JSONResponse:
        return _error(502, {"message": str(exc), "rolled": exc.rolled, "failed": exc.failed})

    @app.exception_handler(httpx.HTTPError)
    async def voiceplane_upstream_error_handler(
        _request: Request, exc: httpx.HTTPError
    ) -> JSONResponse:
        # Upstream (LiveKit, Daily, TURN, runner) failures are a bad gateway, not our 500. The
        # message is logged, not returned: it may carry upstream URLs or bodies.
        logger.warning("Upstream HTTP error: %s", type(exc).__name__)
        return _error(502, "Upstream service request failed")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        ctx: GatewayContext | None = getattr(request.app.state, "ctx", None)
        if ctx is None:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "checks": {"lifespan": "initializing"}},
            )
        active_ws = websocket_transport.ACTIVE_PROXIED_WEBSOCKETS
        # When draining, return immediately with zero dependency I/O so preStop polling
        # never stalls or times out on a slow Redis/Postgres check and drops live calls.
        if is_draining():
            return JSONResponse(
                status_code=503,
                content={
                    "status": "draining",
                    "checks": {},
                    "activeWebsockets": active_ws,
                },
            )

        # Readiness is local: is this process up and not draining? Redis and Postgres are
        # probed concurrently and reported (plus logged when degraded) but never fail
        # readiness, because a shared dependency blip must not empty the Service at once.
        async def _probe(name: str, fn: Callable[[], Awaitable[Any]]) -> tuple[str, str]:
            try:
                await asyncio.wait_for(fn(), timeout=0.75)
                return name, "ok"
            except Exception as exc:
                logger.warning(
                    "Readiness dependency check '%s' degraded: %s", name, type(exc).__name__
                )
                return name, f"error: {type(exc).__name__}"

        checks = dict(
            await asyncio.gather(
                _probe("redis", ctx.redis.ping),
                _probe("database", ctx.sessions.ping),
            )
        )
        pool = getattr(ctx, "pool", None)
        if pool is not None and getattr(pool.k8s, "connected", False):
            # Claims wait (bounded) for the first LIST; reported, like Redis and Postgres.
            checks["podCache"] = "ok" if pool.cache.synced else "syncing"
        degraded = any(v != "ok" for v in checks.values())
        return JSONResponse(
            status_code=200,
            content={
                "status": "degraded" if degraded else "ready",
                "checks": checks,
                "activeWebsockets": active_ws,
            },
        )

    # Optional static React dashboard fallback (for local dev/tests; production uses Nginx)
    if cfg.dashboard_dist_dir:
        dist_path = Path(cfg.dashboard_dist_dir)
        if dist_path.is_dir() and (dist_path / "index.html").is_file():
            dist_root = dist_path.resolve()
            assets_dir = dist_root / "assets"
            if assets_dir.is_dir():
                app.mount(
                    "/assets", StaticFiles(directory=str(assets_dir)), name="dashboard-assets"
                )

            @app.get("/{full_path:path}", include_in_schema=False)
            async def serve_spa(full_path: str) -> FileResponse:
                first_seg = full_path.lstrip("/").split("/", 1)[0].lower()
                if first_seg in {"v1", "auth", "scim", "internal", "ws"}:
                    raise HTTPException(status_code=404, detail="Not found")
                if full_path and not full_path.startswith("/") and "\\" not in full_path:
                    candidate = (dist_root / full_path).resolve()
                    if candidate.is_relative_to(dist_root) and candidate.is_file():
                        return FileResponse(str(candidate))
                return FileResponse(str(dist_root / "index.html"))

    return app


app = create_gateway_app()
