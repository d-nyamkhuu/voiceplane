"""Shared dependency container attached to FastAPI app.state."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from redis.asyncio import Redis

from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.pool_manager import PoolManager
from voiceplane_gateway.recording_storage import RecordingStorage
from voiceplane_gateway.transports.daily import DailyProvisioner
from voiceplane_gateway.transports.livekit import LiveKitProvisioner


@dataclass
class GatewayContext:
    settings: GatewaySettings
    redis: Redis
    k8s: K8sControlPlane
    pool: PoolManager
    sessions: SessionStore
    livekit: LiveKitProvisioner | None
    daily: DailyProvisioner
    recordings: RecordingStorage | None = None
    webhook_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    # Long-lived pooled client for gateway -> runner pod traffic (activation, stop, commands,
    # the session proxy), created and closed by the app lifespan. None outside the lifespan.
    runner_http: httpx.AsyncClient | None = None
    # Short-lived per-replica response cache for read-heavy dashboard endpoints.
    response_cache: dict[Any, tuple[float, Any]] = field(default_factory=dict)


def new_runner_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=False,
        timeout=httpx.Timeout(30.0, connect=5.0),
        limits=httpx.Limits(max_connections=500, max_keepalive_connections=100),
    )


@asynccontextmanager
async def runner_client(ctx: GatewayContext) -> AsyncIterator[httpx.AsyncClient]:
    """The shared runner client, or a one-off client when running outside the lifespan."""
    if ctx.runner_http is not None:
        yield ctx.runner_http
        return
    async with new_runner_http_client() as client:
        yield client
