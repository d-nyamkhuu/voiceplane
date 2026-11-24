"""Shared dependency container attached to FastAPI app.state."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.pool_manager import PoolManager
from pipecat_k8s_gateway.transports.daily import DailyProvisioner
from pipecat_k8s_gateway.transports.livekit import LiveKitProvisioner


@dataclass
class GatewayContext:
    settings: GatewaySettings
    redis: Redis
    k8s: K8sControlPlane
    pool: PoolManager
    sessions: SessionStore
    livekit: LiveKitProvisioner
    daily: DailyProvisioner
