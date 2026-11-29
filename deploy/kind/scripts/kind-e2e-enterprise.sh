#!/usr/bin/env bash
# Enterprise end-to-end verification inside a real `kind` Kubernetes cluster:
# Deploys Dex OIDC, Keycloak 26 SAML 2.0, Asterisk PJSIP PBX, RustFS S3, and an in-cluster
# webhook sink as declarative Kubernetes Pods (`voiceplane-test-deps`), upgrades the real
# Voiceplane Helm chart with multi-replica Gateway on the bundled PostgreSQL + LiveKit SIP +
# LiveKit Egress + OIDC + SAML enabled, and runs pure HTTP/kubectl verification in `tests/e2e/test_kind_enterprise.py`.
set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-voiceplane}"
IMAGE_TAG="${IMAGE_TAG:-dev}"
SKIP_BUILD="${SKIP_BUILD:-0}"
CLEANUP_TEST_DEPS="${CLEANUP_TEST_DEPS:-0}"
# Slower machines (e.g. shared CI runners) can raise these.
HELM_TIMEOUT="${HELM_TIMEOUT:-240s}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-180s}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
PYTEST="${ROOT_DIR}/.venv/bin/pytest"
# shellcheck source=deploy/kind/scripts/lib.sh
source "${ROOT_DIR}/deploy/kind/scripts/lib.sh"

PF_PIDS=()
PF_LOG_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vp-pf.XXXXXX")"
cleanup() {
  for pid in "${PF_PIDS[@]:-}"; do
    kill "${pid}" 2>/dev/null || true
  done
  rm -rf "${PF_LOG_DIR}"
  if [ "${CLEANUP_TEST_DEPS}" = "1" ]; then
    kubectl delete namespace voiceplane-test-deps --ignore-not-found --wait=false >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "==> [1/9] Ensuring kind cluster '${CLUSTER_NAME}' exists..."
if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  kind create cluster --name "${CLUSTER_NAME}" --config "${ROOT_DIR}/deploy/kind/kind-config.yaml"
else
  echo "Cluster '${CLUSTER_NAME}' already exists."
fi

if [ "${SKIP_BUILD}" != "1" ]; then
  echo "==> [2/9] Building and loading Voiceplane images (tag=${IMAGE_TAG})..."
  for target in operator gateway runner-base; do
    docker build --target "${target}" -t "voiceplane/${target}:${IMAGE_TAG}" -f "${ROOT_DIR}/deploy/docker/python.Dockerfile" "${ROOT_DIR}"
  done
  docker build -t "voiceplane/dashboard:${IMAGE_TAG}" -f "${ROOT_DIR}/dashboard/Dockerfile" "${ROOT_DIR}"
  docker build --build-arg "RUNNER_BASE=voiceplane/runner-base:${IMAGE_TAG}" -t "voiceplane/example-livekit-agent:${IMAGE_TAG}" -f "${ROOT_DIR}/examples/livekit-agent/Dockerfile" "${ROOT_DIR}"
  for img in operator gateway dashboard runner-base example-livekit-agent; do
    kind load docker-image "voiceplane/${img}:${IMAGE_TAG}" --name "${CLUSTER_NAME}"
  done
else
  echo "==> [2/9] SKIP_BUILD=1: reusing existing Voiceplane images in kind."
fi

# Public dependency images: preloading only saves the nodes a pull, so it is best-effort (our own
# voiceplane/* images above are single-platform and must load).
echo "==> [3/9] Preloading enterprise dependency images into kind '${CLUSTER_NAME}' (best-effort)..."
ENTERPRISE_IMAGES=(
  "postgres:17.12-alpine"
  "ghcr.io/dexidp/dex:v2.41.1"
  "quay.io/keycloak/keycloak:26.0"
  "livekit/sip:v1.25.0"
  "livekit/egress:v1.15.0"
  "andrius/asterisk:latest"
  "rustfs/rustfs:latest"
)
for img in "${ENTERPRISE_IMAGES[@]}"; do
  preload_public_image "${img}" "${CLUSTER_NAME}"
done

echo "==> [4/9] Deploying declarative test dependencies in namespace 'voiceplane-test-deps'..."
kubectl create namespace voiceplane-system --dry-run=client -o yaml | kubectl apply -f -
sed "s|\${IMAGE_TAG}|${IMAGE_TAG}|g" "${ROOT_DIR}/deploy/kind/enterprise/test-deps.yaml" | kubectl apply -f -

for dep in dex rustfs webhook-sink asterisk keycloak; do
  echo "    Waiting for deployment/${dep}..."
  kubectl -n voiceplane-test-deps rollout status "deployment/${dep}" --timeout="${ROLLOUT_TIMEOUT}"
done

echo "==> [5/9] Starting loopback port-forwards to Dex, Keycloak, RustFS, and Webhook Sink..."
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/dex 15556:5556 >"${PF_LOG_DIR}/dex.log" 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/keycloak 18080:8080 >"${PF_LOG_DIR}/kc.log" 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/rustfs 19000:9000 >"${PF_LOG_DIR}/s3.log" 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/webhook-sink 18081:8080 >"${PF_LOG_DIR}/sink.log" 2>&1 &
PF_PIDS+=($!)

for port in 15556 18080 19000 18081; do
  for _ in $(seq 1 30); do
    if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${port}), 1); s.close()" 2>/dev/null; then
      break
    fi
    sleep 0.5
  done
done

echo "==> [6/9] Extracting Keycloak SAML X.509 signing cert and installing Voiceplane Enterprise Helm release..."
KC_CERT=$(python3 - <<'PY'
import urllib.request
import xml.etree.ElementTree as ET

xml_bytes = urllib.request.urlopen(
    "http://127.0.0.1:18080/realms/voiceplane/protocol/saml/descriptor", timeout=20
).read()
root = ET.fromstring(xml_bytes)
ns = {
    "md": "urn:oasis:names:tc:SAML:2.0:metadata",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
}
el = root.find(".//md:KeyDescriptor[@use='signing']//ds:X509Certificate", ns)
if el is None:
    el = root.find(".//ds:X509Certificate", ns)
assert el is not None and el.text, "Keycloak SAML descriptor missing X509Certificate"
print("".join(el.text.split()))
PY
)
[ -n "${KC_CERT}" ] || { echo "Failed to read Keycloak SAML signing certificate" >&2; exit 1; }

api_server_cidr_args
helm upgrade --install voiceplane "${ROOT_DIR}/charts/voiceplane" \
  --namespace voiceplane-system \
  --create-namespace \
  -f "${ROOT_DIR}/deploy/kind/values-kind.yaml" \
  -f "${ROOT_DIR}/deploy/kind/values-kind-enterprise.yaml" \
  "${API_SERVER_ARGS[@]}" \
  --set "operator.image.tag=${IMAGE_TAG}" \
  --set "gateway.image.tag=${IMAGE_TAG}" \
  --set "dashboard.image.tag=${IMAGE_TAG}" \
  --set "gateway.runnerImage.tag=${IMAGE_TAG}" \
  --set-string "gateway.auth.saml.idpX509Cert=${KC_CERT}" \
  --wait --timeout "${HELM_TIMEOUT}"

# On a fresh cluster the VoiceAgent CRD is brand new: the API server refuses VoiceAgents with
# "status unknown for quota" until the quota controller has counted them once.
for _ in $(seq 1 60); do
  used=$(kubectl -n voiceplane-agents get resourcequota voiceplane-tenant-quota \
    -o jsonpath='{.status.used.count/voiceagents\.voiceplane\.io}' 2>/dev/null || true)
  [ -n "${used}" ] && break
  sleep 5
done

echo "==> [7/9] Running enterprise E2E pytest suite against http://localhost:8000..."
VOICEPLANE_KIND_ENTERPRISE_E2E=1 IMAGE_TAG="${IMAGE_TAG}" "${PYTEST}" "${ROOT_DIR}/tests/e2e/test_kind_enterprise.py" -v -s

if [ "${SKIP_UI_E2E:-0}" != "1" ]; then
  echo "==> [8/9] Running the Playwright dashboard UI suite..."
  CLUSTER_NAME="${CLUSTER_NAME}" bash "${ROOT_DIR}/deploy/kind/scripts/kind-e2e-ui.sh"
fi

if [ "${SKIP_UPGRADE_ROLLBACK_E2E:-0}" != "1" ]; then
  echo "==> [9/9] Verifying Helm upgrade (pre-upgrade migrations hook) and helm rollback..."
  PRE_UPGRADE_REV=$(helm history voiceplane -n voiceplane-system --max 1 -o json \
    | python3 -c "import json, sys; print(json.load(sys.stdin)[0]['revision'])")
  [ -n "${PRE_UPGRADE_REV}" ] || { echo "Failed to read Helm release revision" >&2; exit 1; }
  helm upgrade voiceplane "${ROOT_DIR}/charts/voiceplane" \
    --namespace voiceplane-system \
    -f "${ROOT_DIR}/deploy/kind/values-kind.yaml" \
    -f "${ROOT_DIR}/deploy/kind/values-kind-enterprise.yaml" \
    "${API_SERVER_ARGS[@]}" \
    --set "operator.image.tag=${IMAGE_TAG}" \
    --set "gateway.image.tag=${IMAGE_TAG}" \
    --set "dashboard.image.tag=${IMAGE_TAG}" \
    --set "gateway.runnerImage.tag=${IMAGE_TAG}" \
    --set-string "gateway.auth.saml.idpX509Cert=${KC_CERT}" \
    --set-string "gateway.podAnnotations.voiceplane-e2e-upgrade=rev2" \
    --wait --timeout "${HELM_TIMEOUT}"
  kubectl -n voiceplane-system rollout status deployment/voiceplane-gateway --timeout="${ROLLOUT_TIMEOUT}"
  curl -fsS http://localhost:8000/healthz >/dev/null
  helm test voiceplane -n voiceplane-system

  echo "    Rolling back Voiceplane release to revision ${PRE_UPGRADE_REV}..."
  helm rollback voiceplane "${PRE_UPGRADE_REV}" \
    --namespace voiceplane-system \
    --wait --timeout "${HELM_TIMEOUT}"
  kubectl -n voiceplane-system rollout status deployment/voiceplane-gateway --timeout="${ROLLOUT_TIMEOUT}"
  curl -fsS http://localhost:8000/healthz >/dev/null
  helm test voiceplane -n voiceplane-system
  echo "    Upgrade + rollback verified cleanly!"
fi
echo ""
echo "ALL KIND ENTERPRISE E2E CHECKS PASSED!"
