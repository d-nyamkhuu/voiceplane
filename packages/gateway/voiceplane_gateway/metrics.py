"""Prometheus observability metrics for the Session Gateway."""

from prometheus_client import Counter, Gauge, Histogram

SESSIONS_STARTED = Counter(
    "voiceplane_gateway_sessions_started_total",
    "Total agent sessions started",
    ["agent", "transport", "claim_type"],  # claim_type: warm | cold
)

SESSIONS_COMPLETED = Counter(
    "voiceplane_gateway_sessions_completed_total",
    "Total agent sessions completed",
    ["agent", "status"],
)

SESSIONS_ACTIVE = Gauge(
    "voiceplane_gateway_sessions_active",
    "Currently active agent sessions",
    ["agent"],
)

REJECTED_429 = Counter(
    "voiceplane_gateway_rejected_429_total",
    "Session start requests rejected due to maxAgents saturation",
    ["agent"],
)

POD_CLAIM_DURATION = Histogram(
    "voiceplane_gateway_pod_claim_seconds",
    "Time taken to claim a warm or cold-start pod",
    ["agent", "claim_type"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)

POD_CLAIM_CONFLICTS = Counter(
    "voiceplane_gateway_pod_claim_conflicts_total",
    "Claim/release patches the API server rejected, by reason",
    # lost_race: a JSON Patch test no longer held (another writer won; expected under load)
    # terminating: the claimed pod turned out to be deleting or not Ready
    # invalid_patch: a 422 that was not a failed test (a bug; logged as an error)
    # gone: the pod was deleted
    ["reason"],
)

POD_CACHE_SIZE = Gauge(
    "voiceplane_gateway_pod_cache_pods",
    "Managed agent pods in this replica's watch cache",
)

POD_CACHE_RELISTS = Counter(
    "voiceplane_gateway_pod_cache_relists_total",
    "Times the pod watch cache re-listed (gone: resourceVersion expired)",
    ["reason"],
)

COLD_START_WAITERS = Gauge(
    "voiceplane_gateway_cold_start_waiters",
    "Session starts on this replica waiting for a cold-start pod",
    ["namespace", "agent"],
)
