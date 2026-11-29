#!/usr/bin/env bash
# Local end-to-end verification of Voiceplane on a real 3-node GKE Standard cluster
# (Dataplane V2 + Workload Identity Federation + Artifact Registry + GCS recordings).
#
# Usage:
#   make gke-e2e                          # Build, create cluster, run all tests, tear down
#   KEEP_CLUSTER=1 make gke-e2e           # Keep cluster after run for debugging
#   make gke-e2e-down                     # Tear down a kept/interrupted cluster & resources
#   SKIP_UI_E2E=1 SKIP_UPGRADE_ROLLBACK_E2E=1 make gke-e2e
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=deploy/cloud/lib.sh
source "${ROOT_DIR}/deploy/cloud/lib.sh"

require_cmd gcloud
require_cmd gke-gcloud-auth-plugin "Run: gcloud components install gke-gcloud-auth-plugin"
require_cmd kubectl
require_cmd helm
require_cmd docker

GCP_PROJECT="${GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
if [ -z "${GCP_PROJECT}" ] || [ "${GCP_PROJECT}" = "(unset)" ]; then
  echo "ERROR: set GCP_PROJECT or configure a default gcloud project." >&2
  exit 1
fi
GCP_PROJECT_NUMBER="$(gcloud projects describe "${GCP_PROJECT}" --format='value(projectNumber)')"
GCP_REGION="${GCP_REGION:-us-central1}"
GCP_ZONE="${GCP_ZONE:-${GCP_REGION}-a}"
GKE_CLUSTER_NAME="${GKE_CLUSTER_NAME:-voiceplane-gke-e2e}"
GKE_MACHINE_TYPE="${GKE_MACHINE_TYPE:-e2-standard-2}"
GKE_NUM_NODES="${GKE_NUM_NODES:-3}"
GKE_DISK_SIZE="${GKE_DISK_SIZE:-40}"
AR_REPO="${AR_REPO:-voiceplane-e2e}"
GCS_BUCKET="${GCS_BUCKET:-voiceplane-e2e-${GCP_PROJECT_NUMBER}}"
IMAGE_TAG="${IMAGE_TAG:-gke-e2e}"
SKIP_BUILD="${SKIP_BUILD:-0}"
KEEP_CLUSTER="${KEEP_CLUSTER:-0}"
TEARDOWN_ONLY="${TEARDOWN_ONLY:-0}"
HELM_TIMEOUT="${HELM_TIMEOUT:-360s}"

AR_PREFIX="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT}/${AR_REPO}"
NODE_SA="${GCP_PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vp-gke-e2e.XXXXXX")"
export KUBECONFIG="${WORK_DIR}/kubeconfig"

teardown_gke() {
  echo ""
  echo "==> Tearing down GKE E2E resources in project '${GCP_PROJECT}'..."
  if gcloud container clusters describe "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
    gcloud container clusters get-credentials "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" >/dev/null 2>&1 || true
    helm uninstall voiceplane -n voiceplane-system 2>/dev/null || true
    kubectl delete svc -n voiceplane-system voiceplane-dashboard --ignore-not-found --wait=true 2>/dev/null || true
    kubectl delete pvc --all -n voiceplane-system --wait=true 2>/dev/null || true
    kubectl delete ns voiceplane-test-deps voiceplane-agents voiceplane-system --ignore-not-found --wait=false 2>/dev/null || true
    sleep 15
  fi

  if gcloud storage buckets describe "gs://${GCS_BUCKET}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
    gcloud storage rm -r "gs://${GCS_BUCKET}" || true
  fi
  if gcloud artifacts repositories describe "${AR_REPO}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
    gcloud artifacts repositories delete "${AR_REPO}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" --quiet || true
  fi
  if gcloud container clusters describe "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
    gcloud container clusters delete "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" --quiet
  fi

  echo "==> Orphan check (clusters / instances / disks / forwarding-rules / addresses / AR repos):"
  gcloud container clusters list --project="${GCP_PROJECT}" --filter="name=${GKE_CLUSTER_NAME}" --format="value(name)" || true
  gcloud compute forwarding-rules list --project="${GCP_PROJECT}" --format="value(name)" || true
  gcloud compute disks list --project="${GCP_PROJECT}" --format="value(name)" || true
}

cleanup() {
  local rc=$?
  if [ "${KEEP_CLUSTER}" = "1" ] && [ "${TEARDOWN_ONLY}" != "1" ]; then
    echo ""
    echo "KEEP_CLUSTER=1 set — leaving GKE cluster '${GKE_CLUSTER_NAME}' running."
    echo "Run 'make gke-e2e-down' when finished to avoid ongoing GCP charges."
  else
    teardown_gke || true
  fi
  rm -rf "${WORK_DIR}"
  exit "${rc}"
}

if [ "${TEARDOWN_ONLY}" = "1" ]; then
  teardown_gke
  rm -rf "${WORK_DIR}"
  exit 0
fi

trap cleanup EXIT

echo "==> [1/7] Ensuring Artifact Registry repo '${AR_REPO}' and building/pushing images BEFORE cluster creation..."
if ! gcloud artifacts repositories describe "${AR_REPO}" --location="${GCP_REGION}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${GCP_REGION}" \
    --project="${GCP_PROJECT}" \
    --description="Temporary Voiceplane GKE E2E test images"
fi
gcloud artifacts repositories add-iam-policy-binding "${AR_REPO}" \
  --location="${GCP_REGION}" \
  --project="${GCP_PROJECT}" \
  --member="serviceAccount:${NODE_SA}" \
  --role="roles/artifactregistry.reader" >/dev/null

gcloud auth configure-docker "${GCP_REGION}-docker.pkg.dev" --quiet

DIGESTS_FILE="${WORK_DIR}/digests.env"
if [ "${SKIP_BUILD}" != "1" ]; then
  cloud_build_and_push_images "${ROOT_DIR}" "${AR_PREFIX}" "${IMAGE_TAG}" "${DIGESTS_FILE}"
else
  : > "${DIGESTS_FILE}"
  for img in runner-base operator gateway dashboard example-livekit-agent; do
    digest="$(gcloud artifacts docker images describe "${AR_PREFIX}/voiceplane/${img}:${IMAGE_TAG}" \
      --format='value(image_summary.digest)')"
    var_name="$(echo "${img}" | tr '[:lower:]-' '[:upper:]_')_DIGEST"
    echo "${var_name}=${digest}" >> "${DIGESTS_FILE}"
  done
fi
# shellcheck disable=SC1090
source "${DIGESTS_FILE}"

echo "==> [2/7] Creating ${GKE_NUM_NODES}-node GKE cluster '${GKE_CLUSTER_NAME}' (${GKE_MACHINE_TYPE}, ${GCP_ZONE})..."
if ! gcloud container clusters describe "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
  gcloud container clusters create "${GKE_CLUSTER_NAME}" \
    --project="${GCP_PROJECT}" \
    --zone="${GCP_ZONE}" \
    --num-nodes="${GKE_NUM_NODES}" \
    --machine-type="${GKE_MACHINE_TYPE}" \
    --disk-type=pd-balanced \
    --disk-size="${GKE_DISK_SIZE}" \
    --enable-dataplane-v2 \
    --workload-pool="${GCP_PROJECT}.svc.id.goog" \
    --release-channel=regular \
    --logging=SYSTEM \
    --monitoring=SYSTEM \
    --scopes=cloud-platform
fi
gcloud container clusters get-credentials "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}"

echo "==> [3/7] Creating GCS bucket 'gs://${GCS_BUCKET}' and binding Workload Identity IAM..."
if ! gcloud storage buckets describe "gs://${GCS_BUCKET}" --project="${GCP_PROJECT}" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${GCS_BUCKET}" \
    --project="${GCP_PROJECT}" \
    --location="${GCP_REGION}" \
    --uniform-bucket-level-access \
    --public-access-prevention
fi
for ksa in voiceplane-gateway voiceplane-egress; do
  gcloud storage buckets add-iam-policy-binding "gs://${GCS_BUCKET}" \
    --member="principal://iam.googleapis.com/projects/${GCP_PROJECT_NUMBER}/locations/global/workloadIdentityPools/${GCP_PROJECT}.svc.id.goog/subject/ns/voiceplane-system/sa/${ksa}" \
    --role="roles/storage.objectUser" >/dev/null
done

echo "==> [4/7] Deploying enterprise test dependencies (Dex, Keycloak, Asterisk, webhook-sink)..."
cloud_deploy_test_deps "${ROOT_DIR}" "${WORK_DIR}" "${AR_PREFIX}/voiceplane/gateway@${GATEWAY_DIGEST}"
cloud_create_secrets "${WORK_DIR}"
cloud_extract_keycloak_cert "${WORK_DIR}/kc-cert.txt"
KC_CERT="$(cat "${WORK_DIR}/kc-cert.txt")"

echo "==> [5/7] Generating GKE productionGuard values and installing Voiceplane Helm release..."
API_CIDRS_YAML="$(cloud_discover_api_server_cidrs_yaml)"
POD_CIDR="$(gcloud container clusters describe "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" --format='value(clusterIpv4Cidr)')"
SVC_CIDR="$(gcloud container clusters describe "${GKE_CLUSTER_NAME}" --zone="${GCP_ZONE}" --project="${GCP_PROJECT}" --format='value(servicesIpv4Cidr)')"
NODE_SUBNET="$(gcloud compute networks subnets describe default --region="${GCP_REGION}" --project="${GCP_PROJECT}" --format='value(ipCidrRange)')"

cat > "${WORK_DIR}/values-gke.yaml" <<EOF
platform:
  productionGuard: true
  agentsNamespace: voiceplane-agents
  imageRegistry: ${AR_PREFIX}

operator:
  replicas: 2
  leaderElection: true
  image:
    repository: voiceplane/operator
    tag: ${IMAGE_TAG}
    digest: ${OPERATOR_DIGEST}

gateway:
  replicas: 2
  publicUrl: "http://localhost:8000"
  existingSecret: voiceplane-app-secrets
  persistence:
    enabled: false
  image:
    repository: voiceplane/gateway
    tag: ${IMAGE_TAG}
    digest: ${GATEWAY_DIGEST}
  runnerImage:
    repository: voiceplane/runner-base
    tag: ${IMAGE_TAG}
    digest: ${RUNNER_BASE_DIGEST}
  allowedInternalHosts: "dex.voiceplane-test-deps.svc.cluster.local,webhook-sink.voiceplane-test-deps.svc.cluster.local"
  recordingStorage:
    backend: gcs
    gcs:
      bucket: "${GCS_BUCKET}"
      prefix: "gateway-recordings"
      existingSecret: ""
  auth:
    mode: enforced
    cookieSecure: false
    localEnabled: true
    adminEmail: "admin@voiceplane.local"
    oauth2:
      enabled: true
      providerName: "Dex"
      authorizeUrl: "http://127.0.0.1:15556/dex/auth"
      tokenUrl: "http://dex.voiceplane-test-deps.svc.cluster.local:5556/dex/token"
      userinfoUrl: "http://dex.voiceplane-test-deps.svc.cluster.local:5556/dex/userinfo"
      clientId: "voiceplane-dex"
      scopes: "openid email profile"
      defaultRole: "viewer"
      adminEmails: "alice@acme.example"
    saml:
      enabled: true
      providerName: "Keycloak"
      idpEntityId: "http://127.0.0.1:18080/realms/voiceplane"
      idpSsoUrl: "http://127.0.0.1:18080/realms/voiceplane/protocol/saml"
      defaultRole: "viewer"
      groupRoleMapJson: '{"voice-operators":"operator"}'
      groupNamespaceMapJson: '{"voice-operators":["voiceplane-agents"]}'

dashboard:
  enabled: true
  service:
    type: LoadBalancer
  image:
    repository: voiceplane/dashboard
    tag: ${IMAGE_TAG}
    digest: ${DASHBOARD_DIGEST}

postgresql:
  enabled: true
  primary:
    persistence:
      size: 2Gi

valkey:
  persistence:
    size: 2Gi

livekit:
  service:
    type: ClusterIP

livekit-server:
  livekit:
    rtc:
      use_external_ip: false
    redis:
      address: voiceplane-valkey:6379

coturn:
  enabled: true

sip:
  enabled: true
  podHostNetwork: true
  sip:
    use_external_ip: false
    local_net: "${NODE_SUBNET}"
  service:
    type: ClusterIP
  affinity:
    podAntiAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        - labelSelector:
            matchLabels:
              app.kubernetes.io/name: valkey
          topologyKey: kubernetes.io/hostname

egress:
  enabled: true
  egress:
    redis:
      address: voiceplane-valkey:6379
    storage:
      gcp:
        bucket: "${GCS_BUCKET}"
  resources:
    requests:
      cpu: 250m
      memory: 512Mi
    limits:
      cpu: 1500m
      memory: 1536Mi

networkPolicy:
  enabled: true
  defaultDeny: true
  apiServerCidrs:
${API_CIDRS_YAML}
  gatewayAllowedEgressCidrs:
    - "${POD_CIDR}"
    - "${SVC_CIDR}"
  livekitSipAllowedEgressCidrs:
    - "${POD_CIDR}"
    - "${SVC_CIDR}"
  livekitEgressAllowedEgressCidrs: []
  hostNetworkDiscovery:
    enabled: true
EOF

cloud_apply_test_deps_netpol
helm upgrade --install voiceplane "${ROOT_DIR}/charts/voiceplane" \
  --namespace voiceplane-system \
  --create-namespace \
  -f "${WORK_DIR}/values-gke.yaml" \
  -f "${WORK_DIR}/infra-secrets.yaml" \
  --set-string "gateway.auth.saml.idpX509Cert=${KC_CERT}" \
  --wait --timeout "${HELM_TIMEOUT}"

echo "==> [6/7] Running enterprise, GCS Workload Identity, UI, and upgrade/rollback verification..."
cloud_run_verification_suites \
  "${ROOT_DIR}" \
  "${WORK_DIR}" \
  "gke" \
  "${GCS_BUCKET}" \
  "${AR_PREFIX}/voiceplane/runner-base@${RUNNER_BASE_DIGEST}" \
  "${WORK_DIR}/values-gke.yaml" \
  "${WORK_DIR}/infra-secrets.yaml" \
  "${WORK_DIR}/kc-cert.txt" \
  "${HELM_TIMEOUT}"

echo ""
echo "==> [7/7] ALL GKE ENTERPRISE + GCS WORKLOAD IDENTITY E2E CHECKS PASSED!"
