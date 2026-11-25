"""FastAPI application factory for the Voiceplane Session Gateway & Control Plane."""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.pool_manager import PoolManager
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
from voiceplane_gateway.transports.daily import DailyProvisioner
from voiceplane_gateway.transports.livekit import LiveKitProvisioner
from voiceplane_gateway.webhooks import run_webhook_worker

logger = logging.getLogger("voiceplane_gateway")

_RETENTION_SWEEP_SECONDS = 3600


async def _purge_expired_timelines(
    db: SessionStore, retention_days: int, *, startup_jitter: bool = True
) -> None:
    """C1: delete call timeline events & recordings past retention period, once an hour."""
    if startup_jitter:
        await asyncio.sleep(secrets.SystemRandom().uniform(0.1, 15.0))
    while True:
        try:
            cutoff = datetime.now(UTC) - timedelta(days=retention_days)
            purged = await db.purge_session_events(cutoff)
            purged_recs = await db.purge_session_recordings(cutoff)
            if purged or purged_recs:
                logger.info(
                    "Purged %d call timeline events and %d recordings older than %s",
                    purged,
                    purged_recs,
                    cutoff,
                )
        except Exception:
            logger.warning("Call timeline retention sweep failed", exc_info=True)
        await asyncio.sleep(_RETENTION_SWEEP_SECONDS)


def create_gateway_app(
    settings: GatewaySettings | None = None,
    redis_client: Redis | None = None,
    k8s_client: K8sControlPlane | None = None,
    session_store: SessionStore | None = None,
    enforce_security: bool | None = None,
) -> FastAPI:
    """Build the gateway app.

    ``enforce_security`` (default: on whenever settings come from the environment, i.e. a real
    deployment) refuses to start with empty, short or published secrets and serves Prometheus
    metrics on the separate ``metrics_port`` only.
    """
    cfg = settings or GatewaySettings()
    production = settings is None if enforce_security is None else enforce_security
    owns_redis = redis_client is None
    owns_k8s = k8s_client is None
    owns_db = session_store is None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if production:
            cfg.enforce_security()
            if cfg.metrics_port > 0:
                # Separate, unrouted port: /metrics is never reachable through nginx/ingress.
                start_http_server(cfg.metrics_port)
        redis = redis_client or Redis.from_url(cfg.redis_url, decode_responses=True)
        k8s = k8s_client or K8sControlPlane(default_namespace=cfg.agents_namespace)
        if owns_k8s:
            await k8s.connect()
        db = session_store or SessionStore(cfg.database_url)
        await db.init_db()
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
        retention_task = (
            asyncio.create_task(_purge_expired_timelines(db, cfg.session_event_retention_days))
            if cfg.session_event_retention_days > 0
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
        for bg_task in (webhook_task, retention_task):
            if bg_task is not None:
                bg_task.cancel()
                with suppress(asyncio.CancelledError):
                    await bg_task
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
