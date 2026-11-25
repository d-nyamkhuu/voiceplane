"""Shared dependency container attached to FastAPI app.state."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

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
