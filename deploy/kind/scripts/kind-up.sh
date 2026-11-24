#!/usr/bin/env bash
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-pipecat-k8s}"
IMAGE_TAG="${IMAGE_TAG:-dev}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

echo "==> [1/4] Ensuring kind cluster '${CLUSTER_NAME}' exists..."
if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  kind create cluster --name "${CLUSTER_NAME}" --config "${ROOT_DIR}/deploy/kind/kind-config.yaml"
else
  echo "Cluster '${CLUSTER_NAME}' already exists."
fi

echo "==> [2/4] Building Docker images (tag=${IMAGE_TAG})..."
docker build -t "pipecat-k8s/operator:${IMAGE_TAG}" -f "${ROOT_DIR}/packages/operator/Dockerfile" "${ROOT_DIR}"
docker build -t "pipecat-k8s/gateway:${IMAGE_TAG}" -f "${ROOT_DIR}/packages/gateway/Dockerfile" "${ROOT_DIR}"
docker build -t "pipecat-k8s/dashboard:${IMAGE_TAG}" -f "${ROOT_DIR}/dashboard/Dockerfile" "${ROOT_DIR}"
docker build -t "pipecat-k8s/example-livekit-agent:${IMAGE_TAG}" -f "${ROOT_DIR}/examples/livekit-agent/Dockerfile" "${ROOT_DIR}"

echo "==> [3/4] Loading images into kind cluster '${CLUSTER_NAME}'..."
kind load docker-image "pipecat-k8s/operator:${IMAGE_TAG}" --name "${CLUSTER_NAME}"
kind load docker-image "pipecat-k8s/gateway:${IMAGE_TAG}" --name "${CLUSTER_NAME}"
kind load docker-image "pipecat-k8s/dashboard:${IMAGE_TAG}" --name "${CLUSTER_NAME}"
kind load docker-image "pipecat-k8s/example-livekit-agent:${IMAGE_TAG}" --name "${CLUSTER_NAME}"

echo "==> [4/4] Installing pipecat-kubernetes Helm chart..."
helm upgrade --install pipecat "${ROOT_DIR}/charts/pipecat-kubernetes" \
  --namespace pipecat-system \
  --create-namespace \
  --set "operator.image.tag=${IMAGE_TAG}" \
  --set "gateway.image.tag=${IMAGE_TAG}" \
  --set "dashboard.image.tag=${IMAGE_TAG}" \
  --wait --timeout 180s

echo ""
echo "pipecat-kubernetes is UP!"
echo "  Dashboard & API: http://localhost:8000"
echo "  LiveKit WS:      ws://localhost:7880"
echo "  Prometheus:      http://localhost:8000/metrics"
