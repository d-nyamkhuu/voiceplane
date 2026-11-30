"""Redis credentials reach the gateway and operator outside the URL (the chart keeps the URL
credential-free and passes the password from a Secret)."""

from __future__ import annotations

import pytest
from redis.asyncio import Redis
from voiceplane_gateway.config import GatewaySettings
from voiceplane_operator.main import OperatorConfig


def test_gateway_reads_redis_credentials_separately_and_the_operator_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VOICEPLANE_REDIS_URL", "rediss://valkey.example:6380/2")
    monkeypatch.setenv("VOICEPLANE_REDIS_USERNAME", "vp")
    monkeypatch.setenv("VOICEPLANE_REDIS_PASSWORD", "p@ss/:#word")
    monkeypatch.setenv("REDIS_URL", "rediss://valkey.example:6380/2")
    monkeypatch.setenv("REDIS_USERNAME", "vp")
    monkeypatch.setenv("REDIS_PASSWORD", "p@ss/:#word")
    gw = GatewaySettings()
    op = OperatorConfig()
    assert (gw.redis_username, gw.redis_password) == ("vp", "p@ss/:#word")
    # Warm-pool state lives in pod labels: the operator has no Redis settings at all.
    assert not any(name.startswith("redis") for name in type(op).model_fields)
    # A password with URL-special characters needs no escaping when passed this way.
    kwargs = Redis.from_url(gw.redis_url, username="vp", password=gw.redis_password)
    conn = kwargs.connection_pool.connection_kwargs
    assert (conn["host"], conn["port"], conn["db"]) == ("valkey.example", 6380, 2)
    assert (conn["username"], conn["password"]) == ("vp", "p@ss/:#word")
