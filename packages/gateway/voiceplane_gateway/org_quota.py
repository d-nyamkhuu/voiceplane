"""Atomic per-organization concurrent-session reservations (SPEC-4).

The sorted set holds every running and starting session of an organization (seeded from the
database once, see :func:`ensure_seeded`); ``max(set size, db count)`` is compared against the
limit inside one Lua call.

Counting ``status == 'active'`` rows and inserting the session row later is check-then-act:
concurrent starts (on any replica) all read the same count and all pass. Instead every start
reserves a slot in a Redis sorted set (member = session id, score = expiry) with one Lua call
that also compares against the database count, and the slot is released when the session
finishes or the start rolls back. Expired entries are pruned on every call, so a slot leaked
by a crash frees itself after the session's maximum lifetime.
"""

from __future__ import annotations

import time

from redis.asyncio import Redis

# KEYS[1] = set; ARGV = session_id, limit, db_active, now, expires_at
_RESERVE_LUA = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[4])
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return {1, redis.call('ZCARD', KEYS[1])}
end
local held = redis.call('ZCARD', KEYS[1])
local db_active = tonumber(ARGV[3])
local used = held
if db_active > used then used = db_active end
if used >= tonumber(ARGV[2]) then
  return {0, used}
end
redis.call('ZADD', KEYS[1], ARGV[5], ARGV[1])
local target_exp = math.floor(tonumber(ARGV[5])) + 60
local desired_ttl = target_exp - math.floor(tonumber(ARGV[4]))
if desired_ttl < 1 then desired_ttl = 1 end
local cur_ttl = redis.call('TTL', KEYS[1])
if cur_ttl < 0 or desired_ttl > cur_ttl then
  redis.call('EXPIREAT', KEYS[1], target_exp)
end
return {1, used + 1}
"""

# Monotonically extend a key's expiry without shrinking an existing longer TTL (M-5).
# KEYS[1] = key; ARGV = now, target_exp
_EXTEND_EXPIREAT_LUA = """
local target_exp = math.floor(tonumber(ARGV[2]))
local desired_ttl = target_exp - math.floor(tonumber(ARGV[1]))
if desired_ttl < 1 then desired_ttl = 1 end
local cur_ttl = redis.call('TTL', KEYS[1])
if cur_ttl < 0 or desired_ttl > cur_ttl then
  redis.call('EXPIREAT', KEYS[1], target_exp)
  return 1
end
return 0
"""


def org_active_sessions_key(namespace: str) -> str:
    return f"voiceplane:org-active-sessions:{namespace}"


async def reserve_org_session(
    redis: Redis,
    namespace: str,
    session_id: str,
    *,
    limit: int,
    db_active: int,
    ttl_seconds: int,
) -> tuple[bool, int]:
    """Reserve a concurrent-session slot. Returns ``(granted, used_including_this)``."""
    now = time.time()
    res = await redis.eval(
        _RESERVE_LUA,
        1,
        org_active_sessions_key(namespace),
        session_id,
        str(limit),
        str(db_active),
        str(now),
        str(now + max(60, ttl_seconds)),
    )
    return bool(int(res[0])), int(res[1])


async def ensure_seeded(
    redis: Redis,
    namespace: str,
    active_session_ids: list[str],
    *,
    ttl_seconds: int,
) -> None:
    """Seed the set from the database's active sessions when it doesn't exist yet.

    The set holds every running *and* starting session. Sessions started before this code (or
    before a Redis flush) aren't in it, so the first reservation after that seeds them;
    ZADD NX makes concurrent seeding idempotent.
    """
    key = org_active_sessions_key(namespace)
    if await redis.exists(key) or not active_session_ids:
        return
    now = time.time()
    expires = now + max(60, ttl_seconds)
    await redis.zadd(key, {sid: expires for sid in active_session_ids}, nx=True)
    await redis.eval(_EXTEND_EXPIREAT_LUA, 1, key, str(now), str(int(expires) + 60))


async def release_org_session(redis: Redis, namespace: str, session_id: str) -> None:
    await redis.zrem(org_active_sessions_key(namespace), session_id)
