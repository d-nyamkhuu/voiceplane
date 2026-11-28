"""Redis key conventions and atomic Lua scripts for sub-10ms warm pod claiming."""

from __future__ import annotations

DEMAND_CHANNEL = "voiceplane:demand"
POD_READY_CHANNEL_PREFIX = "voiceplane:ready"


def warm_pool_key(namespace: str, agent: str, revision: str) -> str:
    return f"voiceplane:warm:{namespace}:{agent}:{revision}"


def pod_meta_key(namespace: str, pod_name: str) -> str:
    return f"voiceplane:pod:{namespace}:{pod_name}"


def active_session_key(session_id: str) -> str:
    return f"voiceplane:session:{session_id}"


def agent_revision_key(namespace: str, agent: str) -> str:
    return f"voiceplane:rev:{namespace}:{agent}"


def agent_canary_revision_key(namespace: str, agent: str) -> str:
    return f"voiceplane:canary_rev:{namespace}:{agent}"


def agent_active_set_key(namespace: str, agent: str) -> str:
    return f"voiceplane:active_set:{namespace}:{agent}"


def demand_counter_key(namespace: str, agent: str) -> str:
    return f"voiceplane:demand_count:{namespace}:{agent}"


def revision_demand_counter_key(namespace: str, agent: str, revision: str) -> str:
    return f"voiceplane:demand_rev:{namespace}:{agent}:{revision}"


def pod_ready_channel(namespace: str, agent: str) -> str:
    return f"{POD_READY_CHANNEL_PREFIX}:{namespace}:{agent}"


def pod_owner_key(namespace: str, pod_name: str) -> str:
    return f"voiceplane:podowner:{namespace}:{pod_name}"


def pod_claimed_at_key(namespace: str, pod_name: str) -> str:
    return f"voiceplane:podclaimed_at:{namespace}:{pod_name}"


def ws_token_used_key(jti: str) -> str:
    return f"voiceplane:wstoken:{jti}"


# Atomically pops one warm pod from the current revision set, skipping any stale set entries
# whose pod metadata has already been deleted, records session ownership + claim timestamp,
# and adds the pod to the active set. Prevents double-claiming across multiple Gateway replicas.
#
# KEYS[1] = warm_pool_key(ns, agent, rev)
# KEYS[2] = active_session_key(session_id)
# KEYS[3] = agent_active_set_key(ns, agent)
# ARGV[1] = session_id
# ARGV[2] = ttl_seconds
# ARGV[3] = max_agents
# ARGV[4] = namespace
# ARGV[5] = agent
# ARGV[6] = revision
# ARGV[7] = now_unix_seconds (optional; defaults to 0)
#
# Returns:
#   { "OK", pod_name, pod_meta_json }
#   { "FULL" }   -> active_count >= max_agents
#   { "EMPTY" }  -> no warm pods available, but below max_agents (trigger cold start)
CLAIM_WARM_POD_LUA = """
local active_count = redis.call('SCARD', KEYS[3])
local max_agents = tonumber(ARGV[3])
if active_count >= max_agents then
  return {'FULL'}
end

local ttl = tonumber(ARGV[2])
local ns = ARGV[4]
local now_ts = ARGV[7] or '0'

while true do
  local pod_name = redis.call('SPOP', KEYS[1])
  if not pod_name then
    return {'EMPTY'}
  end

  local pod_key = 'voiceplane:pod:' .. ns .. ':' .. pod_name
  local pod_meta = redis.call('GET', pod_key)
  if pod_meta then
    redis.call('SADD', KEYS[3], pod_name)
    redis.call('SET', KEYS[2], pod_meta, 'EX', ttl)
    local owner_key = 'voiceplane:podowner:' .. ns .. ':' .. pod_name
    redis.call('SET', owner_key, ARGV[1], 'EX', ttl)
    local claimed_at_key = 'voiceplane:podclaimed_at:' .. ns .. ':' .. pod_name
    redis.call('SET', claimed_at_key, now_ts, 'EX', ttl)
    return {'OK', pod_name, pod_meta}
  end
end
"""

# Atomically registers a warm pod ONLY if it is not currently claimed/active in Redis.
# Prevents Operator <-> Gateway TOCTOU races from re-adding an already-claimed pod back
# into the warm pool while its Kubernetes state label patch is still in flight.
#
# KEYS[1] = warm_pool_key(ns, agent, rev)
# KEYS[2] = pod_meta_key(ns, pod_name)
# KEYS[3] = pod_owner_key(ns, pod_name)
# KEYS[4] = agent_active_set_key(ns, agent)
# ARGV[1] = pod_name
# ARGV[2] = pod_meta_json
REGISTER_WARM_POD_LUA = """
if redis.call('EXISTS', KEYS[3]) == 1 or redis.call('SISMEMBER', KEYS[4], ARGV[1]) == 1 then
  return 0
end
redis.call('SET', KEYS[2], ARGV[2])
redis.call('SADD', KEYS[1], ARGV[1])
return 1
"""

# Atomically releases an active pod and clears session ownership, but only if the
# releasing session still owns the pod (compare-and-delete), or the pod is still in the
# active set with an expired owner key. A stale or duplicate release for a pod that has
# already been released or claimed by another session is a no-op returning 0.
# KEYS[1] = active_session_key(session_id)
# KEYS[2] = agent_active_set_key(ns, agent)
# KEYS[3] = pod_owner_key(ns, pod_name)
# ARGV[1] = pod_name
# ARGV[2] = session_id
# ARGV[3] = namespace (optional, clears pod_claimed_at_key)
RELEASE_POD_LUA = """
local owner = redis.call('GET', KEYS[3])
if owner then
  if owner ~= ARGV[2] then
    redis.call('DEL', KEYS[1])
    return 0
  end
elseif redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 0 then
  redis.call('DEL', KEYS[1])
  return 0
end
redis.call('DEL', KEYS[1])
redis.call('SREM', KEYS[2], ARGV[1])
redis.call('DEL', KEYS[3])
if ARGV[3] and ARGV[3] ~= '' then
  redis.call('DEL', 'voiceplane:podclaimed_at:' .. ARGV[3] .. ':' .. ARGV[1])
end
return 1
"""

# Atomically removes a pod from the warm pool and deletes its metadata ONLY if it has not been
# concurrently claimed by the Gateway.
# KEYS[1] = warm_pool_key(ns, agent, rev)
# KEYS[2] = pod_meta_key(ns, pod_name)
# KEYS[3] = pod_owner_key(ns, pod_name)
# KEYS[4] = agent_active_set_key(ns, agent)
# ARGV[1] = pod_name
REMOVE_WARM_POD_LUA = """
if KEYS[1] ~= '' then
  redis.call('SREM', KEYS[1], ARGV[1])
end
if redis.call('EXISTS', KEYS[3]) == 0 and redis.call('SISMEMBER', KEYS[4], ARGV[1]) == 0 then
  redis.call('DEL', KEYS[2])
  return 1
end
return 0
"""

# Atomically decrements a demand counter, deleting it when <= 0 so TTL is never lost and
# concurrent INCRs are never clobbered.
# KEYS[1] = demand key
DECR_DEMAND_FLOOR_LUA = """
local val = redis.call('DECR', KEYS[1])
if val <= 0 then
  redis.call('DEL', KEYS[1])
  return 0
end
return val
"""
