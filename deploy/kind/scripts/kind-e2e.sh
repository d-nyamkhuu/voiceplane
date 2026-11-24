#!/usr/bin/env bash
set -euo pipefail

GATEWAY_URL="${GATEWAY_URL:-http://localhost:8000}"
AGENT_NAME="e2e-voice-agent"

echo "==> [1/6] Checking Gateway health..."
curl -fsS "${GATEWAY_URL}/healthz" | grep -q '"ok"'

echo "==> [2/6] Deploying PipecatAgent '${AGENT_NAME}' (minAgents=1, maxAgents=3)..."
curl -fsS -X POST "${GATEWAY_URL}/v1/agents" \
  -H "Content-Type: application/json" \
  -d "{
    \"name\": \"${AGENT_NAME}\",
    \"spec\": {
      \"image\": \"pipecat-k8s/example-livekit-agent:dev\",
      \"agentProfile\": \"agent-1x\",
      \"scaling\": {\"minAgents\": 1, \"maxAgents\": 3},
      \"transports\": {\"default\": \"livekit\"}
    }
  }" > /dev/null

echo "==> [3/6] Waiting for 1 pre-warmed pod to become WARM..."
for i in $(seq 1 40); do
  WARM=$(kubectl -n pipecat-agents get pods -l "pipecat.ai/agent=${AGENT_NAME},pipecat.ai/state=warm" --no-headers 2>/dev/null | wc -l)
  if [ "${WARM}" -ge 1 ]; then
    echo "Pre-warmed pod ready!"
    break
  fi
  sleep 2
done
[ "${WARM}" -ge 1 ]

echo "==> [4/6] Starting LiveKit session via Pipecat Cloud-compatible POST /v1/public/${AGENT_NAME}/start..."
START_JSON=$(curl -fsS -X POST "${GATEWAY_URL}/v1/public/${AGENT_NAME}/start" \
  -H "Content-Type: application/json" \
  -d '{"createLiveKitRoom": true, "body": {"holdSeconds": 60}}')
echo "${START_JSON}"
SESSION_ID=$(echo "${START_JSON}" | python3 -c "import sys,json; print(json.load(sys.stdin)['sessionId'])")
POD_NAME=$(echo "${START_JSON}" | python3 -c "import sys,json; print(json.load(sys.stdin)['podName'])")

echo "==> [5/6] Verifying per-session HTTP proxy (/v1/public/${AGENT_NAME}/sessions/${SESSION_ID}/ping)..."
curl -fsS "${GATEWAY_URL}/v1/public/${AGENT_NAME}/sessions/${SESSION_ID}/ping" | grep -q '"pong":true'

echo "==> [6/6] Triggering rolling update & verifying zero-downtime DRAINING on active pod '${POD_NAME}'..."
curl -fsS -X POST "${GATEWAY_URL}/v1/agents" \
  -H "Content-Type: application/json" \
  -d "{
    \"name\": \"${AGENT_NAME}\",
    \"spec\": {
      \"image\": \"pipecat-k8s/example-livekit-agent:dev\",
      \"env\": [{\"name\": \"ROLLOUT_VERSION\", \"value\": \"v2\"}],
      \"scaling\": {\"minAgents\": 1, \"maxAgents\": 3},
      \"transports\": {\"default\": \"livekit\"}
    }
  }" > /dev/null

sleep 4
POD_STATE=$(kubectl -n pipecat-agents get pod "${POD_NAME}" -o jsonpath='{.metadata.labels.pipecat\.ai/state}')
echo "Active call pod state during rolling update: ${POD_STATE}"
[ "${POD_STATE}" = "draining" ]

echo "==> Stopping session ${SESSION_ID} and cleaning up..."
curl -fsS -X POST "${GATEWAY_URL}/v1/sessions/${SESSION_ID}/stop" > /dev/null
curl -fsS -X DELETE "${GATEWAY_URL}/v1/agents/${AGENT_NAME}" > /dev/null
echo "ALL E2E CHECKS PASSED!"
