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


def agent_active_set_key(namespace: str, agent: str) -> str:
    return f"voiceplane:active_set:{namespace}:{agent}"


def demand_counter_key(namespace: str, agent: str) -> str:
    return f"voiceplane:demand_count:{namespace}:{agent}"


def pod_ready_channel(namespace: str, agent: str) -> str:
    return f"{POD_READY_CHANNEL_PREFIX}:{namespace}:{agent}"


def pod_owner_key(namespace: str, pod_name: str) -> str:
    return f"voiceplane:podowner:{namespace}:{pod_name}"


def ws_token_used_key(jti: str) -> str:
    return f"voiceplane:wstoken:{jti}"


# Atomically pops one warm pod from the current revision set, records session ownership,
# and adds the pod to the active set. Prevents any double-claiming across multiple Gateway replicas.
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

local pod_name = redis.call('SPOP', KEYS[1])
if not pod_name then
  return {'EMPTY'}
end

local pod_key = 'voiceplane:pod:' .. ARGV[4] .. ':' .. pod_name
local pod_meta = redis.call('GET', pod_key)
if not pod_meta then
  return {'EMPTY'}
end

redis.call('SADD', KEYS[3], pod_name)
redis.call('SET', KEYS[2], pod_meta, 'EX', tonumber(ARGV[2]))
local owner_key = 'voiceplane:podowner:' .. ARGV[4] .. ':' .. pod_name
redis.call('SET', owner_key, ARGV[1], 'EX', tonumber(ARGV[2]))
return {'OK', pod_name, pod_meta}
"""

# Atomically releases an active pod and clears session ownership, but only if the
# releasing session still owns the pod (compare-and-delete). A stale or duplicate release
# for a pod that has since been claimed by another session is a no-op returning 0.
# KEYS[1] = active_session_key(session_id)
# KEYS[2] = agent_active_set_key(ns, agent)
# KEYS[3] = pod_owner_key(ns, pod_name)
# ARGV[1] = pod_name
# ARGV[2] = session_id
RELEASE_POD_LUA = """
local owner = redis.call('GET', KEYS[3])
if owner and owner ~= ARGV[2] then
  redis.call('DEL', KEYS[1])
  return 0
end
redis.call('DEL', KEYS[1])
redis.call('SREM', KEYS[2], ARGV[1])
redis.call('DEL', KEYS[3])
return 1
"""
