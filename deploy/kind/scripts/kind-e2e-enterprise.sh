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
cleanup() {
  for pid in "${PF_PIDS[@]:-}"; do
    kill "${pid}" 2>/dev/null || true
  done
  if [ "${CLEANUP_TEST_DEPS}" = "1" ]; then
    kubectl delete namespace voiceplane-test-deps --ignore-not-found --wait=false >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "==> [1/8] Ensuring kind cluster '${CLUSTER_NAME}' exists..."
if ! kind get clusters | grep -qx "${CLUSTER_NAME}"; then
  kind create cluster --name "${CLUSTER_NAME}" --config "${ROOT_DIR}/deploy/kind/kind-config.yaml"
else
  echo "Cluster '${CLUSTER_NAME}' already exists."
fi

if [ "${SKIP_BUILD}" != "1" ]; then
  echo "==> [2/8] Building and loading Voiceplane images (tag=${IMAGE_TAG})..."
  for target in operator gateway runner-base; do
    docker build --target "${target}" -t "voiceplane/${target}:${IMAGE_TAG}" -f "${ROOT_DIR}/deploy/docker/python.Dockerfile" "${ROOT_DIR}"
  done
  docker build -t "voiceplane/dashboard:${IMAGE_TAG}" -f "${ROOT_DIR}/dashboard/Dockerfile" "${ROOT_DIR}"
  docker build --build-arg "RUNNER_BASE=voiceplane/runner-base:${IMAGE_TAG}" -t "voiceplane/example-livekit-agent:${IMAGE_TAG}" -f "${ROOT_DIR}/examples/livekit-agent/Dockerfile" "${ROOT_DIR}"
  for img in operator gateway dashboard runner-base example-livekit-agent; do
    kind load docker-image "voiceplane/${img}:${IMAGE_TAG}" --name "${CLUSTER_NAME}"
  done
else
  echo "==> [2/8] SKIP_BUILD=1: reusing existing Voiceplane images in kind."
fi

# Public dependency images: preloading only saves the nodes a pull, so it is best-effort (our own
# voiceplane/* images above are single-platform and must load).
echo "==> [3/8] Preloading enterprise dependency images into kind '${CLUSTER_NAME}' (best-effort)..."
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

echo "==> [4/8] Deploying declarative test dependencies in namespace 'voiceplane-test-deps'..."
kubectl create namespace voiceplane-system --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f "${ROOT_DIR}/deploy/kind/enterprise/test-deps.yaml"

for dep in dex rustfs webhook-sink asterisk keycloak; do
  echo "    Waiting for deployment/${dep}..."
  kubectl -n voiceplane-test-deps rollout status "deployment/${dep}" --timeout="${ROLLOUT_TIMEOUT}"
done

echo "==> [5/8] Starting loopback port-forwards to Dex, Keycloak, RustFS, and Webhook Sink..."
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/dex 15556:5556 >/tmp/vp-pf-dex.log 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/keycloak 18080:8080 >/tmp/vp-pf-kc.log 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/rustfs 19000:9000 >/tmp/vp-pf-s3.log 2>&1 &
PF_PIDS+=($!)
kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/webhook-sink 18081:8080 >/tmp/vp-pf-sink.log 2>&1 &
PF_PIDS+=($!)

for port in 15556 18080 19000 18081; do
  for _ in $(seq 1 30); do
    if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${port}), 1); s.close()" 2>/dev/null; then
      break
    fi
    sleep 0.5
  done
done

echo "==> [6/8] Extracting Keycloak SAML X.509 signing cert and installing Voiceplane Enterprise Helm release..."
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

echo "==> [7/8] Running enterprise E2E pytest suite against http://localhost:8000..."
VOICEPLANE_KIND_ENTERPRISE_E2E=1 "${PYTEST}" "${ROOT_DIR}/tests/e2e/test_kind_enterprise.py" -v -s

if [ "${SKIP_UI_E2E:-0}" != "1" ]; then
  echo "==> [8/8] Running the Playwright dashboard UI suite..."
  bash "${ROOT_DIR}/deploy/kind/scripts/kind-e2e-ui.sh"
fi
echo ""
echo "ALL KIND ENTERPRISE E2E CHECKS PASSED!"
