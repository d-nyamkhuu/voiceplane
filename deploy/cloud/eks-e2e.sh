#!/usr/bin/env bash
# Local end-to-end verification of Voiceplane on a real 3-node AWS EKS cluster
# (AWS VPC CNI NetworkPolicy + IRSA + ECR + S3 recordings + EBS CSI, public subnets / no NAT GW).
#
# Usage:
#   make eks-e2e                          # Build, create cluster, run all tests, tear down
#   KEEP_CLUSTER=1 make eks-e2e           # Keep cluster after run for debugging
#   make eks-e2e-down                     # Tear down a kept/interrupted cluster & resources
#   SKIP_UI_E2E=1 SKIP_UPGRADE_ROLLBACK_E2E=1 make eks-e2e
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=deploy/cloud/lib.sh
source "${ROOT_DIR}/deploy/cloud/lib.sh"

require_cmd aws
require_cmd eksctl "Install eksctl: https://eksctl.io/installation/"
require_cmd kubectl
require_cmd helm
require_cmd docker

AWS_REGION="${AWS_REGION:-us-east-1}"
export AWS_REGION
AWS_ACCOUNT_ID="${AWS_ACCOUNT_ID:-$(aws sts get-caller-identity --query Account --output text)}"
if [ -z "${AWS_ACCOUNT_ID}" ]; then
  echo "ERROR: AWS CLI is not authenticated (run 'aws configure' or 'aws sso login')." >&2
  exit 1
fi

EKS_CLUSTER_NAME="${EKS_CLUSTER_NAME:-voiceplane-eks-e2e}"
EKS_K8S_VERSION="${EKS_K8S_VERSION:-1.32}"
EKS_NODE_TYPE="${EKS_NODE_TYPE:-t3.large}"
EKS_NUM_NODES="${EKS_NUM_NODES:-3}"
EKS_VOLUME_SIZE="${EKS_VOLUME_SIZE:-40}"
ECR_NAMESPACE="${ECR_NAMESPACE:-voiceplane-e2e}"
S3_BUCKET="${S3_BUCKET:-voiceplane-e2e-${AWS_ACCOUNT_ID}-${AWS_REGION}}"
IMAGE_TAG="${IMAGE_TAG:-eks-e2e}"
SKIP_BUILD="${SKIP_BUILD:-0}"
KEEP_CLUSTER="${KEEP_CLUSTER:-0}"
TEARDOWN_ONLY="${TEARDOWN_ONLY:-0}"
HELM_TIMEOUT="${HELM_TIMEOUT:-360s}"

ECR_HOST="${AWS_ACCOUNT_ID}.dkr.ecr.${AWS_REGION}.amazonaws.com"
ECR_PREFIX="${ECR_HOST}/${ECR_NAMESPACE}"
S3_POLICY_NAME="${EKS_CLUSTER_NAME}-s3-recordings"
S3_POLICY_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:policy/${S3_POLICY_NAME}"

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vp-eks-e2e.XXXXXX")"
export KUBECONFIG="${WORK_DIR}/kubeconfig"

teardown_eks() {
  echo ""
  echo "==> Tearing down EKS E2E resources in account '${AWS_ACCOUNT_ID}' (${AWS_REGION})..."
  if aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" >/dev/null 2>&1; then
    aws eks update-kubeconfig --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --kubeconfig "${KUBECONFIG}" >/dev/null 2>&1 || true
    helm uninstall voiceplane -n voiceplane-system 2>/dev/null || true
    kubectl delete svc -n voiceplane-system voiceplane-dashboard --ignore-not-found --wait=true 2>/dev/null || true
    kubectl delete pvc --all -n voiceplane-system --wait=true 2>/dev/null || true
    kubectl delete ns voiceplane-test-deps voiceplane-agents voiceplane-system --ignore-not-found --wait=false 2>/dev/null || true
    sleep 20
  fi

  if aws s3api head-bucket --bucket "${S3_BUCKET}" --region "${AWS_REGION}" >/dev/null 2>&1; then
    aws s3 rb "s3://${S3_BUCKET}" --force --region "${AWS_REGION}" || true
  fi

  for img in runner-base operator gateway dashboard example-livekit-agent; do
    aws ecr delete-repository --repository-name "${ECR_NAMESPACE}/voiceplane/${img}" \
      --region "${AWS_REGION}" --force >/dev/null 2>&1 || true
  done

  if aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" >/dev/null 2>&1; then
    eksctl delete cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --wait
  fi

  # Remove standalone S3 IAM policy after IRSA stacks are deleted by eksctl.
  if aws iam get-policy --policy-arn "${S3_POLICY_ARN}" >/dev/null 2>&1; then
    for ver in $(aws iam list-policy-versions --policy-arn "${S3_POLICY_ARN}" --query 'Versions[?!IsDefaultVersion].VersionId' --output text 2>/dev/null || true); do
      aws iam delete-policy-version --policy-arn "${S3_POLICY_ARN}" --version-id "${ver}" >/dev/null 2>&1 || true
    done
    aws iam delete-policy --policy-arn "${S3_POLICY_ARN}" >/dev/null 2>&1 || true
  fi

  echo "==> Orphan check (EKS cluster / S3 bucket / ECR repos):"
  aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --query 'cluster.status' --output text 2>/dev/null || echo "EKS cluster deleted."
  aws s3api head-bucket --bucket "${S3_BUCKET}" --region "${AWS_REGION}" 2>/dev/null && echo "WARNING: S3 bucket still exists!" || echo "S3 bucket deleted."
}

cleanup() {
  local rc=$?
  if [ "${KEEP_CLUSTER}" = "1" ] && [ "${TEARDOWN_ONLY}" != "1" ]; then
    echo ""
    echo "KEEP_CLUSTER=1 set — leaving EKS cluster '${EKS_CLUSTER_NAME}' running."
    echo "Run 'make eks-e2e-down' when finished to avoid ongoing AWS charges."
  else
    teardown_eks || true
  fi
  rm -rf "${WORK_DIR}"
  exit "${rc}"
}

if [ "${TEARDOWN_ONLY}" = "1" ]; then
  teardown_eks
  rm -rf "${WORK_DIR}"
  exit 0
fi

trap cleanup EXIT

echo "==> [1/7] Ensuring ECR repositories and building/pushing images BEFORE cluster creation..."
for img in runner-base operator gateway dashboard example-livekit-agent; do
  aws ecr describe-repositories --repository-names "${ECR_NAMESPACE}/voiceplane/${img}" --region "${AWS_REGION}" >/dev/null 2>&1 || \
    aws ecr create-repository --repository-name "${ECR_NAMESPACE}/voiceplane/${img}" --region "${AWS_REGION}" >/dev/null
done
aws ecr get-login-password --region "${AWS_REGION}" | docker login --username AWS --password-stdin "${ECR_HOST}"

DIGESTS_FILE="${WORK_DIR}/digests.env"
if [ "${SKIP_BUILD}" != "1" ]; then
  cloud_build_and_push_images "${ROOT_DIR}" "${ECR_PREFIX}" "${IMAGE_TAG}" "${DIGESTS_FILE}"
else
  : > "${DIGESTS_FILE}"
  for img in runner-base operator gateway dashboard example-livekit-agent; do
    digest="$(aws ecr describe-images --repository-name "${ECR_NAMESPACE}/voiceplane/${img}" \
      --image-ids "imageTag=${IMAGE_TAG}" --region "${AWS_REGION}" \
      --query 'imageDetails[0].imageDigest' --output text)"
    var_name="$(echo "${img}" | tr '[:lower:]-' '[:upper:]_')_DIGEST"
    echo "${var_name}=${digest}" >> "${DIGESTS_FILE}"
  done
fi
# shellcheck disable=SC1090
source "${DIGESTS_FILE}"

echo "==> [2/7] Creating ${EKS_NUM_NODES}-node EKS cluster '${EKS_CLUSTER_NAME}' (${EKS_NODE_TYPE}, public subnets / no NAT GW)..."
if ! aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" >/dev/null 2>&1; then
  cat > "${WORK_DIR}/eksctl-cluster.yaml" <<EOF
apiVersion: eksctl.io/v1alpha5
kind: ClusterConfig
metadata:
  name: ${EKS_CLUSTER_NAME}
  region: ${AWS_REGION}
  version: "${EKS_K8S_VERSION}"
vpc:
  nat:
    gateway: Disable
iam:
  withOIDC: true
addons:
  - name: vpc-cni
    configurationValues: '{"enableNetworkPolicy": "true"}'
  - name: coredns
  - name: kube-proxy
  - name: aws-ebs-csi-driver
    wellKnownPolicies:
      ebsCSIController: true
managedNodeGroups:
  - name: workers
    instanceType: ${EKS_NODE_TYPE}
    desiredCapacity: ${EKS_NUM_NODES}
    minSize: ${EKS_NUM_NODES}
    maxSize: ${EKS_NUM_NODES}
    volumeSize: ${EKS_VOLUME_SIZE}
    volumeType: gp3
    privateNetworking: false
    iam:
      withAddonPolicies:
        imageBuilder: true
        ebs: true
EOF
  eksctl create cluster -f "${WORK_DIR}/eksctl-cluster.yaml"
fi
aws eks update-kubeconfig --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --kubeconfig "${KUBECONFIG}"

# Ensure gp3 StorageClass is default for bundled PostgreSQL and Valkey PVCs.
kubectl apply -f - <<'EOF'
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: gp3
  annotations:
    storageclass.kubernetes.io/is-default-class: "true"
provisioner: ebs.csi.aws.com
volumeBindingMode: WaitForFirstConsumer
parameters:
  type: gp3
EOF
kubectl patch storageclass gp2 -p '{"metadata": {"annotations":{"storageclass.kubernetes.io/is-default-class":"false"}}}' 2>/dev/null || true

echo "==> [3/7] Creating S3 bucket '${S3_BUCKET}' and IRSA IAM roles for Gateway and Egress..."
if ! aws s3api head-bucket --bucket "${S3_BUCKET}" --region "${AWS_REGION}" >/dev/null 2>&1; then
  if [ "${AWS_REGION}" = "us-east-1" ]; then
    aws s3api create-bucket --bucket "${S3_BUCKET}" --region "${AWS_REGION}" >/dev/null
  else
    aws s3api create-bucket --bucket "${S3_BUCKET}" --region "${AWS_REGION}" \
      --create-bucket-configuration "LocationConstraint=${AWS_REGION}" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "${S3_BUCKET}" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi

cat > "${WORK_DIR}/s3-policy.json" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::${S3_BUCKET}/*"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::${S3_BUCKET}"
    }
  ]
}
EOF
if ! aws iam get-policy --policy-arn "${S3_POLICY_ARN}" >/dev/null 2>&1; then
  aws iam create-policy --policy-name "${S3_POLICY_NAME}" --policy-document "file://${WORK_DIR}/s3-policy.json" >/dev/null
fi

for ksa in voiceplane-gateway voiceplane-egress; do
  eksctl create iamserviceaccount \
    --cluster="${EKS_CLUSTER_NAME}" \
    --region="${AWS_REGION}" \
    --namespace=voiceplane-system \
    --name="${ksa}" \
    --role-name="${EKS_CLUSTER_NAME}-${ksa}" \
    --attach-policy-arn="${S3_POLICY_ARN}" \
    --role-only \
    --override-existing-serviceaccounts \
    --approve >/dev/null
done
GW_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${EKS_CLUSTER_NAME}-voiceplane-gateway"
EGRESS_ROLE_ARN="arn:aws:iam::${AWS_ACCOUNT_ID}:role/${EKS_CLUSTER_NAME}-voiceplane-egress"

echo "==> [4/7] Deploying enterprise test dependencies (Dex, Keycloak, Asterisk, webhook-sink)..."
cloud_deploy_test_deps "${ROOT_DIR}" "${WORK_DIR}" "${ECR_PREFIX}/voiceplane/gateway@${GATEWAY_DIGEST}"
cloud_create_secrets "${WORK_DIR}"
cloud_extract_keycloak_cert "${WORK_DIR}/kc-cert.txt"
KC_CERT="$(cat "${WORK_DIR}/kc-cert.txt")"

echo "==> [5/7] Generating EKS productionGuard values and installing Voiceplane Helm release..."
API_CIDRS_YAML="$(cloud_discover_api_server_cidrs_yaml)"
VPC_ID="$(aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --query 'cluster.resourcesVpcConfig.vpcId' --output text)"
VPC_CIDR="$(aws ec2 describe-vpcs --vpc-ids "${VPC_ID}" --region "${AWS_REGION}" --query 'Vpcs[0].CidrBlock' --output text)"
SVC_CIDR="$(aws eks describe-cluster --name "${EKS_CLUSTER_NAME}" --region "${AWS_REGION}" --query 'cluster.kubernetesNetworkConfig.serviceIpv4Cidr' --output text)"

cat > "${WORK_DIR}/values-eks.yaml" <<EOF
platform:
  productionGuard: true
  agentsNamespace: voiceplane-agents
  imageRegistry: ${ECR_PREFIX}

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
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: "${GW_ROLE_ARN}"
  allowedInternalHosts: "dex.voiceplane-test-deps.svc.cluster.local,webhook-sink.voiceplane-test-deps.svc.cluster.local"
  recordingStorage:
    backend: s3
    s3:
      bucket: "${S3_BUCKET}"
      region: "${AWS_REGION}"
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
    annotations:
      service.beta.kubernetes.io/aws-load-balancer-type: "nlb"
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
    local_net: "${VPC_CIDR}"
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
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: "${EGRESS_ROLE_ARN}"
  egress:
    redis:
      address: voiceplane-valkey:6379
    storage:
      s3:
        bucket: "${S3_BUCKET}"
        region: "${AWS_REGION}"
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
    - "${VPC_CIDR}"
    - "${SVC_CIDR}"
  livekitSipAllowedEgressCidrs:
    - "${VPC_CIDR}"
    - "${SVC_CIDR}"
  livekitEgressAllowedEgressCidrs: []
  hostNetworkDiscovery:
    enabled: true
EOF

cloud_apply_test_deps_netpol
helm upgrade --install voiceplane "${ROOT_DIR}/charts/voiceplane" \
  --namespace voiceplane-system \
  --create-namespace \
  -f "${WORK_DIR}/values-eks.yaml" \
  -f "${WORK_DIR}/infra-secrets.yaml" \
  --set-string "gateway.auth.saml.idpX509Cert=${KC_CERT}" \
  --wait --timeout "${HELM_TIMEOUT}"

echo "==> [6/7] Running enterprise, S3 IRSA, UI, and upgrade/rollback verification..."
cloud_run_verification_suites \
  "${ROOT_DIR}" \
  "${WORK_DIR}" \
  "eks" \
  "${S3_BUCKET}" \
  "${ECR_PREFIX}/voiceplane/runner-base@${RUNNER_BASE_DIGEST}" \
  "${WORK_DIR}/values-eks.yaml" \
  "${WORK_DIR}/infra-secrets.yaml" \
  "${WORK_DIR}/kc-cert.txt" \
  "${HELM_TIMEOUT}"

echo ""
echo "==> [7/7] ALL EKS ENTERPRISE + S3 IRSA E2E CHECKS PASSED!"
