"""FastAPI application factory for the Voiceplane Session Gateway & Control Plane."""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import start_http_server
from redis.asyncio import Redis

from voiceplane_gateway.auth_service import SECURE_SESSION_COOKIE_NAME, SESSION_COOKIE_NAME
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.csrf import CookieOriginCheckMiddleware
from voiceplane_gateway.db import SessionStore, resolve_database_url
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.log_redaction import install_query_string_redaction
from voiceplane_gateway.pool_manager import PoolManager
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
from voiceplane_gateway.session_lifecycle import finish_session
from voiceplane_gateway.transports.daily import DailyProvisioner
from voiceplane_gateway.transports.livekit import LiveKitProvisioner
from voiceplane_gateway.webhooks import run_webhook_worker

logger = logging.getLogger("voiceplane_gateway")

_RETENTION_SWEEP_SECONDS = 3600
_RETENTION_LOCK_KEY = "voiceplane:lock:retention-sweep"
_REAPER_LOCK_KEY = "voiceplane:lock:session-reaper"
_MAX_SESSION_HARD_CAP_SECONDS = 14400


def _aware_utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


async def run_retention_sweep_once(ctx: GatewayContext) -> dict[str, int]:
    """Run one retention pass across timelines, external recordings, and operational tables."""
    cfg = ctx.settings
    db = ctx.sessions
    now = datetime.now(UTC)
    stats: dict[str, int] = {}

    if cfg.session_event_retention_days > 0:
        cutoff = now - timedelta(days=cfg.session_event_retention_days)
        stats["session_events"] = await db.purge_session_events(cutoff)
        rec_count, uris = await db.purge_session_recordings_with_uris(cutoff)
        stats["session_recordings"] = rec_count
        if ctx.recordings is not None:
            for uri in uris:
                try:
                    await ctx.recordings.delete(uri)
                except Exception:
                    logger.warning("Failed to delete expired recording object %s", uri)

    if cfg.webhook_delivery_retention_days > 0:
        wh_cutoff = now - timedelta(days=cfg.webhook_delivery_retention_days)
        stats["webhook_deliveries"] = await db.purge_webhook_deliveries(wh_cutoff)

    if cfg.session_retention_days > 0:
        sess_cutoff = now - timedelta(days=cfg.session_retention_days)
        stats["sessions"] = await db.purge_old_sessions(sess_cutoff)

    if cfg.audit_log_retention_days > 0:
        audit_cutoff = now - timedelta(days=cfg.audit_log_retention_days)
        stats["audit_logs"] = await db.purge_audit_logs(audit_cutoff)

    if cfg.agent_revision_retention_count > 0:
        stats["agent_revisions"] = await db.prune_agent_revisions(
            keep_latest=cfg.agent_revision_retention_count
        )

    if any(stats.values()):
        await db.incremental_vacuum()
        logger.info("Retention sweep pruned records: %s", stats)
    return stats


async def _purge_expired_timelines(
    ctx: GatewayContext, *, startup_jitter: bool = True
) -> None:
    """Periodic retention sweep across call timelines, recordings, and operational tables."""
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.1, 15.0))
    while True:
        try:
            acquired = await ctx.redis.set(
                _RETENTION_LOCK_KEY, "1", nx=True, ex=max(60, _RETENTION_SWEEP_SECONDS - 60)
            )
            if acquired:
                await run_retention_sweep_once(ctx)
        except Exception:
            logger.warning("Retention sweep failed", exc_info=True)
        await asyncio.sleep(_RETENTION_SWEEP_SECONDS)


async def reap_orphaned_sessions_once(ctx: GatewayContext) -> int:
    """Close active DB sessions whose backing pod died, disappeared, or exceeded max duration."""
    now = datetime.now(UTC)
    grace = max(10, ctx.settings.session_reaper_grace_seconds)
    cutoff = now - timedelta(seconds=grace)
    active_sessions = await ctx.sessions.list_active_sessions(older_than=cutoff, limit=500)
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
        if age_s > max_dur + 120:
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


async def _reap_orphaned_sessions_loop(
    ctx: GatewayContext, *, startup_jitter: bool = True
) -> None:
    """Periodically reconcile orphaned active DB sessions across HA replicas."""
    interval = max(10, ctx.settings.session_reaper_interval_seconds)
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.5, 10.0))
    while True:
        try:
            acquired = await ctx.redis.set(
                _REAPER_LOCK_KEY, "1", nx=True, ex=max(10, interval - 5)
            )
            if acquired:
                await reap_orphaned_sessions_once(ctx)
        except Exception:
            logger.warning("Orphaned session reaper pass failed", exc_info=True)
        await asyncio.sleep(interval)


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
        if production:
            cfg.enforce_security()
            if cfg.metrics_port > 0:
                # Separate, unrouted port: /metrics is never reachable through nginx/ingress.
                start_http_server(cfg.metrics_port)
        redis = redis_client or Redis.from_url(
            cfg.redis_url,
            decode_responses=True,
            username=cfg.redis_username or None,
            password=cfg.redis_password or None,
        )
        k8s = k8s_client or K8sControlPlane(default_namespace=cfg.agents_namespace)
        if owns_k8s:
            await k8s.connect()
        db = session_store or SessionStore(
            resolve_database_url(cfg.database_url, cfg.database_password)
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

        app.state.ctx = GatewayContext(
            settings=cfg,
            redis=redis,
            k8s=k8s,
            pool=PoolManager(redis=redis, k8s=k8s),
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
        )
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
        if owns_k8s:
            try:
                await k8s.refresh_tenant_role_bindings(cfg)
            except Exception:  # noqa: BLE001 - never block start-up on this repair
                logger.warning("Could not refresh tenant RoleBindings", exc_info=True)
        reaper_task = (
            asyncio.create_task(
                _reap_orphaned_sessions_loop(app.state.ctx), name="voiceplane-session-reaper"
            )
            if cfg.session_reaper_interval_seconds > 0
            else None
        )
        webhook_task = (
            asyncio.create_task(
                run_webhook_worker(app.state.ctx), name="voiceplane-webhook-worker"
            )
            if cfg.webhook_worker_enabled
            else None
        )
        yield
        for bg_task in (webhook_task, reaper_task, retention_task):
            if bg_task is not None:
                bg_task.cancel()
                with suppress(asyncio.CancelledError):
                    await bg_task
        if owns_recordings:
            await recordings.close()
        if owns_redis:
            await redis.aclose()
        if owns_k8s:
            await k8s.close()
        if owns_db:
            await db.close()

    app = FastAPI(
        title="Voiceplane Gateway",
        version="0.1.0",
        description=(
            "Self-hosted Kubernetes Session Gateway & Control Plane for Real-Time Voice AI Agents"
        ),
        lifespan=lifespan,
        # D2: never parse a body without a JSON Content-Type as JSON (no preflight-free CSRF).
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
    )
    # D2: cookie-authenticated writes must come from this origin. Added after CORS so it runs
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
        checks: dict[str, str] = {}
        healthy = True
        try:
            await ctx.redis.ping()
            checks["redis"] = "ok"
        except Exception as exc:
            healthy = False
            checks["redis"] = f"error: {type(exc).__name__}"
        try:
            await ctx.sessions.ping()
            checks["database"] = "ok"
        except Exception as exc:
            healthy = False
            checks["database"] = f"error: {type(exc).__name__}"
        return JSONResponse(
            status_code=200 if healthy else 503,
            content={"status": "ready" if healthy else "not_ready", "checks": checks},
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
