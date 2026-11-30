"""Per-organization concurrent-session reservations and quota enforcement."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from voiceplane_gateway.org_quota import ensure_seeded, org_active_sessions_key, reserve_org_session
from voiceplane_gateway.routes.public import (
    _enforce_org_session_quotas,
)

# ---------- atomic org concurrent-session reservation ----------


async def test_concurrent_reservations_never_exceed_limit(redis) -> None:
    import asyncio

    from voiceplane_gateway.org_quota import (
        ensure_seeded,
        release_org_session,
        reserve_org_session,
    )

    # Four calls already running before the reservation set existed.
    await ensure_seeded(redis, "acme", ["r1", "r2", "r3", "r4"], ttl_seconds=600)

    async def attempt(i: int) -> bool:
        granted, _ = await reserve_org_session(
            redis, "acme", f"s{i}", limit=5, db_active=4, ttl_seconds=600
        )
        return granted

    results = await asyncio.gather(*(attempt(i) for i in range(10)))
    assert sum(results) == 1
    winner = f"s{results.index(True)}"
    await release_org_session(redis, "acme", winner)
    granted, _ = await reserve_org_session(
        redis, "acme", "late", limit=5, db_active=4, ttl_seconds=600
    )
    assert granted


# ---------- org_quota monotonic TTL & skip DB query when already seeded ----------


async def test_org_quota_ttl_never_shrinks_and_always_extends(redis) -> None:
    ns = "acme"
    key = org_active_sessions_key(ns)

    # Start a 4-hour session -> TTL ~ 14460s
    granted, _ = await reserve_org_session(
        redis, ns, "long-sess", limit=10, db_active=0, ttl_seconds=14400
    )
    assert granted is True
    long_ttl = await redis.ttl(key)
    assert long_ttl > 14000

    # Short 60s session must NOT shrink the org-wide key's TTL!
    granted2, _ = await reserve_org_session(
        redis, ns, "short-sess", limit=10, db_active=1, ttl_seconds=60
    )
    assert granted2 is True
    after_short_ttl = await redis.ttl(key)
    assert after_short_ttl > 14000

    # Starting with a 60s session and then a 3600s session DOES extend TTL
    ns2 = "beta"
    key2 = org_active_sessions_key(ns2)
    await ensure_seeded(redis, ns2, ["seed-1"], ttl_seconds=60)
    short_ttl = await redis.ttl(key2)
    assert 60 <= short_ttl <= 200
    await reserve_org_session(redis, ns2, "longer", limit=10, db_active=1, ttl_seconds=3600)
    assert await redis.ttl(key2) > 3500


async def test_enforce_org_session_quotas_skips_db_list_sessions_when_seeded(redis) -> None:
    ns = "acme"
    await ensure_seeded(redis, ns, ["existing-1"], ttl_seconds=600)

    list_sessions_mock = AsyncMock(return_value=[])
    quota = SimpleNamespace(
        max_concurrent_sessions=5,
        max_monthly_sessions=None,
        max_monthly_minutes=None,
    )
    usage = SimpleNamespace(
        activeSessions=1, monthlySessions=1, monthlyMinutes=0.0, month="2026-11"
    )
    ctx = SimpleNamespace(
        redis=redis,
        sessions=SimpleNamespace(
            get_org_quota=AsyncMock(return_value=quota),
            compute_org_usage=AsyncMock(return_value=usage),
            list_sessions=list_sessions_mock,
        ),
    )

    await _enforce_org_session_quotas(ctx, ns, session_id="new-sess-2", reservation_ttl=600)  # type: ignore[arg-type]
    # Redis set already existed -> DB list_sessions must NOT be queried!
    list_sessions_mock.assert_not_awaited()
