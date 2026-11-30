#!/usr/bin/env bash
# End-to-end check against the kind cluster brought up by kind-up.sh: deploy, warm pool, LiveKit
# session start, per-session proxy, CLI, zero-downtime rolling update and cleanup.
set -euo pipefail

GATEWAY_URL="${GATEWAY_URL:-http://localhost:8000}"
IMAGE_TAG="${IMAGE_TAG:-dev}"
AGENT_NAME="e2e-voice-agent"
COLD_AGENT="e2e-cold-agent"
NS="voiceplane-agents"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
CLI="${VOICEPLANE_CLI:-${ROOT_DIR}/.venv/bin/voiceplane}"

json() { python3 -c "import sys, json; print(json.load(sys.stdin)$1)"; }

ADMIN_AUTH=""
PRIVATE_KEY_ID=""
PUBLIC_KEY_ID=""
cleanup() {
  [ -n "${ADMIN_AUTH}" ] || return 0
  curl -sS -o /dev/null -X DELETE "${GATEWAY_URL}/v1/agents/${AGENT_NAME}?namespace=${NS}" -H "${ADMIN_AUTH}" || true
  curl -sS -o /dev/null -X DELETE "${GATEWAY_URL}/v1/agents/${COLD_AGENT}?namespace=${NS}" -H "${ADMIN_AUTH}" || true
  [ -n "${METRICS_PF_PID:-}" ] && kill "${METRICS_PF_PID}" 2>/dev/null || true
  for id in "${PRIVATE_KEY_ID}" "${PUBLIC_KEY_ID}"; do
    [ -n "${id}" ] && curl -sS -o /dev/null -X DELETE "${GATEWAY_URL}/v1/api-keys/${id}" -H "${ADMIN_AUTH}" || true
  done
}
trap cleanup EXIT

echo "==> [1/10] Checking Gateway health..."
# Retried: right after kind-up rolls the gateway, the dashboard's nginx can briefly answer 502.
HEALTH=""
for _ in $(seq 1 30); do
  HEALTH=$(curl -fsS "${GATEWAY_URL}/healthz" 2>/dev/null) && break
  sleep 2
done
grep -q '"ok"' <<<"${HEALTH}"

echo "==> [2/10] Signing in as the bootstrap admin (password from the Helm-generated Secret)..."
ADMIN_PASSWORD=$(kubectl -n voiceplane-system get secret voiceplane-secrets -o jsonpath='{.data.adminPassword}' | base64 -d)
LOGIN_BODY=$(python3 -c 'import json, sys; print(json.dumps({"email": "admin@voiceplane.local", "password": sys.argv[1]}))' "${ADMIN_PASSWORD}")
# The session JWT is only returned in the HttpOnly cookie (__Host-voiceplane_session, or
# voiceplane_session when cookie_secure is off); read it from the response headers.
SESSION_JWT=$(curl -fsS -o /dev/null -D - -X POST "${GATEWAY_URL}/auth/login" \
  -H "Content-Type: application/json" -d "${LOGIN_BODY}" \
  | sed -nE 's/^[Ss]et-[Cc]ookie: (__Host-)?voiceplane_session=([^;]+).*/\2/p' | head -n1 | tr -d '\r')
[ -n "${SESSION_JWT}" ] || { echo "Login did not return a session cookie" >&2; exit 1; }
ADMIN_AUTH="Authorization: Bearer ${SESSION_JWT}"

echo "==> [3/10] Creating a private (admin) and a public (operator) API key for '${NS}'..."
create_key() {
  curl -fsS -X POST "${GATEWAY_URL}/v1/api-keys" -H "${ADMIN_AUTH}" -H "Content-Type: application/json" \
    -d "{\"name\": \"kind-e2e-$1-$(date +%s)\", \"keyType\": \"$1\", \"role\": \"$2\", \"allowedNamespaces\": [\"${NS}\"]}"
}
PRIVATE_JSON=$(create_key private admin)
PUBLIC_JSON=$(create_key public operator)
PRIVATE_KEY_ID=$(echo "${PRIVATE_JSON}" | json "['id']")
PUBLIC_KEY_ID=$(echo "${PUBLIC_JSON}" | json "['id']")
PRIVATE_KEY=$(echo "${PRIVATE_JSON}" | json "['key']")
PUBLIC_KEY=$(echo "${PUBLIC_JSON}" | json "['key']")
PRIVATE_AUTH="Authorization: Bearer ${PRIVATE_KEY}"
PUBLIC_AUTH="Authorization: Bearer ${PUBLIC_KEY}"

deploy_agent() {
  curl -fsS -o /dev/null -X POST "${GATEWAY_URL}/v1/agents" -H "${PRIVATE_AUTH}" -H "Content-Type: application/json" \
    -d "{
      \"name\": \"${AGENT_NAME}\",
      \"namespace\": \"${NS}\",
      \"spec\": {
        \"image\": \"voiceplane/example-livekit-agent:${IMAGE_TAG}\",
        \"agentProfile\": \"agent-1x\",
        $1
        \"scaling\": {\"minAgents\": 1, \"maxAgents\": 3},
        \"transports\": {\"default\": \"livekit\"}
      }
    }"
}

echo "==> [4/10] Deploying VoiceAgent '${AGENT_NAME}' (image tag ${IMAGE_TAG}, minAgents=1, maxAgents=3)..."
deploy_agent ""

echo "==> [5/10] Waiting for 1 pre-warmed pod to become WARM..."
WARM=0
for _ in $(seq 1 90); do
  WARM=$(kubectl -n "${NS}" get pods -l "voiceplane.io/agent=${AGENT_NAME},voiceplane.io/state=warm" --no-headers 2>/dev/null | wc -l)
  if [ "${WARM}" -ge 1 ]; then
    echo "Pre-warmed pod ready!"
    break
  fi
  sleep 2
done
if [ "${WARM}" -lt 1 ]; then
  kubectl -n "${NS}" get pods -l "voiceplane.io/agent=${AGENT_NAME}" -o wide >&2
  exit 1
fi

echo "==> [6/10] Starting a LiveKit session via POST /v1/public/${AGENT_NAME}/start and pinging it..."
START_JSON=$(curl -fsS -X POST "${GATEWAY_URL}/v1/public/${AGENT_NAME}/start?namespace=${NS}" \
  -H "${PUBLIC_AUTH}" -H "Content-Type: application/json" \
  -d '{"createLiveKitRoom": true, "body": {"holdSeconds": 60}}')
echo "${START_JSON}"
SESSION_ID=$(echo "${START_JSON}" | json "['sessionId']")
POD_NAME=$(echo "${START_JSON}" | json "['podName']")
PING=$(curl -fsS "${GATEWAY_URL}/v1/public/${AGENT_NAME}/sessions/${SESSION_ID}/ping?namespace=${NS}" -H "${PUBLIC_AUTH}")
grep -q '"pong":true' <<<"${PING}"
curl -fsS -o /dev/null "${GATEWAY_URL}/v1/sessions/${SESSION_ID}?namespace=${NS}" -H "${PRIVATE_AUTH}"
curl -fsS -o /dev/null "${GATEWAY_URL}/v1/sessions/${SESSION_ID}/timeline?namespace=${NS}" -H "${PRIVATE_AUTH}"

echo "==> [7/10] Listing agents with the voiceplane CLI..."
if [ -x "${CLI}" ]; then
  AGENTS_TABLE=$(COLUMNS=250 VOICEPLANE_PRIVATE_API_KEY="${PRIVATE_KEY}" "${CLI}" \
    --gateway-url "${GATEWAY_URL}" agent list --namespace "${NS}")
  grep -q "${AGENT_NAME}" <<<"${AGENTS_TABLE}"
else
  echo "CLI not found at ${CLI} (run 'make install'); skipping."
fi

echo "==> [8/10] Triggering a rolling update & verifying zero-downtime DRAINING on active pod '${POD_NAME}'..."
deploy_agent '"env": [{"name": "ROLLOUT_VERSION", "value": "v2"}],'
POD_STATE=""
for _ in $(seq 1 15); do
  POD_STATE=$(kubectl -n "${NS}" get pod "${POD_NAME}" -o jsonpath='{.metadata.labels.voiceplane\.io/state}')
  [ "${POD_STATE}" = "draining" ] && break
  sleep 1
done
echo "Active call pod state during rolling update: ${POD_STATE}"
[ "${POD_STATE}" = "draining" ]

echo "==> Stopping session ${SESSION_ID}..."
curl -fsS -o /dev/null -X POST "${GATEWAY_URL}/v1/sessions/${SESSION_ID}/stop?namespace=${NS}" -H "${PRIVATE_AUTH}"

# Warm-pool state is the pod labels (docs/design/pool-state-in-kubernetes.md): a cold start is
# signalled by the gateway's in-memory demand (polled by the operator), and the waiting call
# claims the new pod through its own pod watch. Exactly one pod must be created for one call.
echo "==> [9/10] Scale-to-zero: one cold start creates and claims exactly one pod..."
curl -fsS -o /dev/null -X POST "${GATEWAY_URL}/v1/agents" -H "${PRIVATE_AUTH}" -H "Content-Type: application/json" \
  -d "{
    \"name\": \"${COLD_AGENT}\",
    \"namespace\": \"${NS}\",
    \"spec\": {
      \"image\": \"voiceplane/example-livekit-agent:${IMAGE_TAG}\",
      \"agentProfile\": \"agent-1x\",
      \"scaling\": {\"minAgents\": 0, \"maxAgents\": 3, \"coldStartTimeoutSeconds\": 150},
      \"transports\": {\"default\": \"livekit\"}
    }
  }"
sleep 5
BEFORE=$(kubectl -n "${NS}" get pods -l "voiceplane.io/agent=${COLD_AGENT}" --no-headers 2>/dev/null | wc -l)
[ "${BEFORE}" -eq 0 ] || { echo "expected no pods before the first call, found ${BEFORE}" >&2; exit 1; }
COLD_JSON=$(curl -fsS --max-time 170 -X POST "${GATEWAY_URL}/v1/public/${COLD_AGENT}/start?namespace=${NS}" \
  -H "${PUBLIC_AUTH}" -H "Content-Type: application/json" \
  -d '{"createLiveKitRoom": true, "body": {"holdSeconds": 60}}')
COLD_SESSION=$(echo "${COLD_JSON}" | json "['sessionId']")
COLD_POD=$(echo "${COLD_JSON}" | json "['podName']")
COLD_LABEL=$(kubectl -n "${NS}" get pod "${COLD_POD}" -o jsonpath='{.metadata.labels.voiceplane\.io/session-id}')
[ "${COLD_LABEL}" = "${COLD_SESSION}" ] || { echo "cold pod carries session '${COLD_LABEL}'" >&2; exit 1; }
sleep 10  # a stale demand snapshot would start a second pod within a poll or two
CREATED=$(kubectl -n "${NS}" get pods -l "voiceplane.io/agent=${COLD_AGENT}" --no-headers | wc -l)
kubectl -n "${NS}" get pods -l "voiceplane.io/agent=${COLD_AGENT}" -L voiceplane.io/state >&2
[ "${CREATED}" -eq 1 ] || { echo "expected exactly 1 pod for one cold start, found ${CREATED}" >&2; exit 1; }
curl -fsS -o /dev/null -X POST "${GATEWAY_URL}/v1/sessions/${COLD_SESSION}/stop?namespace=${NS}" -H "${PRIVATE_AUTH}"

echo "==> [10/10] Gateway pool metrics: no claim/release patch was malformed..."
kubectl -n voiceplane-system port-forward svc/voiceplane-gateway-metrics 19090:9090 >/dev/null 2>&1 &
METRICS_PF_PID=$!
METRICS=""
for _ in $(seq 1 20); do
  METRICS=$(curl -fsS http://127.0.0.1:19090/metrics 2>/dev/null) && break
  sleep 1
done
grep -E '^voiceplane_gateway_pod_claim_(seconds_count|conflicts_total)' <<<"${METRICS}" || true
if grep -qE '^voiceplane_gateway_pod_claim_conflicts_total\{reason="invalid_patch"\} [1-9]' <<<"${METRICS}"; then
  echo "a pool patch was rejected as malformed (see gateway logs)" >&2
  exit 1
fi
echo "ALL E2E CHECKS PASSED!"
