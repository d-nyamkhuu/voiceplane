#!/usr/bin/env bash
# Shared helpers for local cloud E2E runs (deploy/cloud/gke-e2e.sh and deploy/cloud/eks-e2e.sh).
# Sourced by those scripts; not meant to be executed directly.

require_cmd() {
  local cmd="$1"
  local hint="${2:-}"
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: '${cmd}' is required on PATH.${hint:+ ${hint}}" >&2
    exit 1
  fi
}

# Build and push all 5 Voiceplane images to REGISTRY_PREFIX and write *_DIGEST vars to DIGESTS_FILE.
cloud_build_and_push_images() {
  local root_dir="$1"
  local registry_prefix="$2"
  local tag="$3"
  local digests_file="$4"

  echo "==> Building Python targets (runner-base, operator, gateway)..."
  for target in runner-base operator gateway; do
    docker build --target "${target}" \
      -t "${registry_prefix}/voiceplane/${target}:${tag}" \
      -f "${root_dir}/deploy/docker/python.Dockerfile" "${root_dir}"
  done

  echo "==> Building dashboard..."
  docker build -t "${registry_prefix}/voiceplane/dashboard:${tag}" \
    -f "${root_dir}/dashboard/Dockerfile" "${root_dir}"

  echo "==> Building example-livekit-agent..."
  docker build \
    --build-arg "RUNNER_BASE=${registry_prefix}/voiceplane/runner-base:${tag}" \
    -t "${registry_prefix}/voiceplane/example-livekit-agent:${tag}" \
    -f "${root_dir}/examples/livekit-agent/Dockerfile" "${root_dir}"

  echo "==> Pushing all 5 images to ${registry_prefix}..."
  : > "${digests_file}"
  for img in runner-base operator gateway dashboard example-livekit-agent; do
    local full="${registry_prefix}/voiceplane/${img}:${tag}"
    docker push "${full}"
    local digest
    digest="$(docker inspect --format='{{index .RepoDigests 0}}' "${full}" | awk -F'@' '{print $2}')"
    if [ -z "${digest}" ]; then
      echo "ERROR: could not read pushed digest for ${full}" >&2
      exit 1
    fi
    local var_name
    var_name="$(echo "${img}" | tr '[:lower:]-' '[:upper:]_')_DIGEST"
    echo "${var_name}=${digest}" >> "${digests_file}"
  done
}

# Deploy Dex, Keycloak, Asterisk, and webhook-sink in voiceplane-test-deps (without RustFS),
# using the digest-pinned cloud gateway image for webhook-sink and widening Asterisk's identify CIDRs.
cloud_deploy_test_deps() {
  local root_dir="$1"
  local work_dir="$2"
  local gateway_image="$3"
  local rollout_timeout="${4:-240s}"
  local py="${root_dir}/.venv/bin/python"

  "${py}" - "${root_dir}/deploy/kind/enterprise/test-deps.yaml" "${work_dir}/cloud-test-deps.yaml" "${gateway_image}" <<'PY'
from __future__ import annotations
import sys
from pathlib import Path
import yaml

src, out, gw_img = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
skip = {"rustfs", "rustfs-data", "rustfs-bucket-init", "voiceplane-egress-s3-creds"}
raw = src.read_text().replace("voiceplane/gateway:${IMAGE_TAG}", gw_img)
kept = []
for d in yaml.safe_load_all(raw):
    if d is None:
        continue
    name = d.get("metadata", {}).get("name", "")
    if name in skip:
        continue
    if d.get("kind") == "ConfigMap" and name == "asterisk-config":
        lines = [l for l in d["data"]["pjsip.conf"].splitlines() if not l.strip().startswith("match=")]
        lines += [
            "match=10.0.0.0/8",
            "match=169.254.0.0/16",
            "match=34.118.0.0/16",
            "match=172.16.0.0/12",
            "match=192.168.0.0/16",
        ]
        d["data"]["pjsip.conf"] = "\n".join(lines) + "\n"
    kept.append(d)
out.write_text("\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in kept))
PY

  kubectl create namespace voiceplane-system --dry-run=client -o yaml | kubectl apply -f -
  kubectl apply -f "${work_dir}/cloud-test-deps.yaml"
  for dep in dex webhook-sink asterisk keycloak; do
    echo "    Waiting for deployment/${dep}..."
    kubectl -n voiceplane-test-deps rollout status "deployment/${dep}" --timeout="${rollout_timeout}"
  done
}

# Create strong random voiceplane-app-secrets in voiceplane-system and write infra-secrets.yaml.
cloud_create_secrets() {
  local work_dir="$1"
  python3 - "${work_dir}/infra-secrets.yaml" <<'PY'
import pathlib, secrets, subprocess, sys

def rnd(n: int = 48) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))

app_secrets = {
    "jwtSecret": rnd(48),
    "sessionTokenSecret": rnd(48),
    "internalAuthSecret": rnd(48),
    "proxySharedSecret": rnd(48),
    "adminPassword": rnd(20),
    "oauth2ClientSecret": "dex-client-secret-123",
    "telephonyAuthSecret": rnd(48),
}
cmd = ["kubectl", "-n", "voiceplane-system", "create", "secret", "generic", "voiceplane-app-secrets"]
for k, v in app_secrets.items():
    cmd.append(f"--from-literal={k}={v}")
cmd += ["--dry-run=client", "-o", "yaml"]
manifest = subprocess.check_output(cmd)
subprocess.run(["kubectl", "apply", "-f", "-"], input=manifest, check=True)

lk_secret = rnd(48)
redis_pw = rnd(48)
turn_secret = rnd(48)
pg_pw = rnd(40)
pg_admin_pw = rnd(40)

pathlib.Path(sys.argv[1]).write_text(f"""postgresql:
  auth:
    password: "{pg_pw}"
    postgresPassword: "{pg_admin_pw}"
redis:
  password: "{redis_pw}"
livekit:
  apiSecret: "{lk_secret}"
livekit-server:
  livekit:
    redis:
      password: "{redis_pw}"
egress:
  egress:
    api_secret: "{lk_secret}"
    redis:
      password: "{redis_pw}"
coturn:
  sharedSecret: "{turn_secret}"
""")
PY
}

# Extract Keycloak's SAML X.509 signing certificate via a brief port-forward.
cloud_extract_keycloak_cert() {
  local out_file="$1"
  local pf_log="${out_file}.pf.log"
  kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/keycloak 18080:8080 >"${pf_log}" 2>&1 &
  local pf_pid=$!
  # Ensure port-forward is stopped even if extraction fails.
  local rc=0
  for _ in $(seq 1 40); do
    if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', 18080), 1); s.close()" 2>/dev/null; then
      break
    fi
    sleep 0.5
  done
  python3 - <<'PY' >"${out_file}" || rc=$?
import urllib.request
import xml.etree.ElementTree as ET

xml_bytes = urllib.request.urlopen(
    "http://127.0.0.1:18080/realms/voiceplane/protocol/saml/descriptor", timeout=20
).read()
root = ET.fromstring(xml_bytes)
ns = {"md": "urn:oasis:names:tc:SAML:2.0:metadata", "ds": "http://www.w3.org/2000/09/xmldsig#"}
el = root.find(".//md:KeyDescriptor[@use='signing']//ds:X509Certificate", ns)
if el is None:
    el = root.find(".//ds:X509Certificate", ns)
assert el is not None and el.text, "Keycloak SAML descriptor missing X509Certificate"
print("".join(el.text.split()), end="")
PY
  kill "${pf_pid}" 2>/dev/null || true
  wait "${pf_pid}" 2>/dev/null || true
  [ "${rc}" -eq 0 ] && [ -s "${out_file}" ]
}

# Discover API server endpoint IPs + default/kubernetes ClusterIP as YAML list items.
cloud_discover_api_server_cidrs_yaml() {
  local cidrs
  cidrs="$(
    {
      kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}' 2>/dev/null || true
      echo ""
      kubectl get svc -n default kubernetes -o jsonpath='{.spec.clusterIPs[*]}' 2>/dev/null || true
    } | tr ' ' '\n' | awk 'NF' | sort -u
  )"
  if [ -z "${cidrs}" ]; then
    echo "ERROR: could not discover Kubernetes API server addresses" >&2
    exit 1
  fi
  local ip
  for ip in ${cidrs}; do
    if [[ "${ip}" == *:* ]]; then
      echo "    - \"${ip}/128\""
    else
      echo "    - \"${ip}/32\""
    fi
  done
}

# Allow gateway & livekit-sip to reach voiceplane-test-deps via namespaceSelector (required on
# Cilium / GKE Dataplane V2 where ipBlock ignores in-cluster pod IPs).
cloud_apply_test_deps_netpol() {
  kubectl apply -f - <<'EOF'
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: voiceplane-e2e-test-deps-egress
  namespace: voiceplane-system
spec:
  podSelector:
    matchExpressions:
      - key: app.kubernetes.io/component
        operator: In
        values: ["gateway", "livekit-sip"]
  policyTypes:
    - Egress
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: voiceplane-test-deps
EOF
}

# Wait until the quota controller populates voiceplane-tenant-quota status on a fresh cluster.
cloud_wait_tenant_quota() {
  for _ in $(seq 1 60); do
    local used
    used=$(kubectl -n voiceplane-agents get resourcequota voiceplane-tenant-quota \
      -o jsonpath='{.status.used.count/voiceagents\.voiceplane\.io}' 2>/dev/null || true)
    [ -n "${used}" ] && return 0
    sleep 3
  done
  echo "WARNING: voiceplane-tenant-quota status not populated yet; continuing." >&2
}

# Run pytest cloud E2E, Playwright UI suite against the external LoadBalancer, and upgrade/rollback.
cloud_run_verification_suites() {
  local root_dir="$1"
  local work_dir="$2"
  local cloud_provider="$3"
  local storage_bucket="$4"
  local runner_image="$5"
  local values_file="$6"
  local infra_file="$7"
  local kc_cert_file="$8"
  local helm_timeout="${9:-300s}"
  local pytest_bin="${root_dir}/.venv/bin/pytest"

  cloud_wait_tenant_quota

  echo "==> Running shared cloud enterprise E2E pytest suite (${cloud_provider})..."
  local pf_pids=()
  kubectl -n voiceplane-system port-forward --address 127.0.0.1 svc/voiceplane-dashboard 8000:80 >"${work_dir}/pf-dash.log" 2>&1 &
  pf_pids+=($!)
  kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/dex 15556:5556 >"${work_dir}/pf-dex.log" 2>&1 &
  pf_pids+=($!)
  kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/keycloak 18080:8080 >"${work_dir}/pf-kc.log" 2>&1 &
  pf_pids+=($!)
  kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 svc/webhook-sink 18081:8080 >"${work_dir}/pf-sink.log" 2>&1 &
  pf_pids+=($!)

  for port in 8000 15556 18080 18081; do
    for _ in $(seq 1 40); do
      if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${port}), 1); s.close()" 2>/dev/null; then
        break
      fi
      sleep 0.5
    done
  done

  local rc=0
  VOICEPLANE_CLOUD_E2E=1 \
  CLOUD_PROVIDER="${cloud_provider}" \
  STORAGE_BUCKET="${storage_bucket}" \
  RUNNER_IMAGE="${runner_image}" \
  ADMIN_SECRET_NAME="voiceplane-app-secrets" \
  AWS_REGION="${AWS_REGION:-us-east-1}" \
    "${pytest_bin}" "${root_dir}/tests/e2e/test_cloud_enterprise.py" -v -s || rc=$?

  if [ "${rc}" -eq 0 ] && [ "${SKIP_UI_E2E:-0}" != "1" ]; then
    echo "==> Running full Playwright dashboard UI suite against the external cloud LoadBalancer..."
    local lb_addr
    lb_addr="$(kubectl -n voiceplane-system get svc voiceplane-dashboard -o jsonpath='{.status.loadBalancer.ingress[0].ip}')"
    if [ -z "${lb_addr}" ]; then
      lb_addr="$(kubectl -n voiceplane-system get svc voiceplane-dashboard -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')"
    fi
    local dash_dir="${root_dir}/dashboard"
    if [ ! -d "${dash_dir}/node_modules/@playwright/test" ]; then
      (cd "${dash_dir}" && npm ci --ignore-scripts)
    fi
    local pw_version
    pw_version="$(node -p "require('${dash_dir}/node_modules/@playwright/test/package.json').version")"
    local admin_pw
    admin_pw="$(kubectl -n voiceplane-system get secret voiceplane-app-secrets -o jsonpath='{.data.adminPassword}' | base64 -d)"

    docker run --rm --init --ipc=host --network host \
      -u "$(id -u):$(id -g)" -e HOME=/tmp -e CI=1 \
      -e "VOICEPLANE_UI_URL=http://${lb_addr}" \
      -e "VOICEPLANE_ADMIN_EMAIL=admin@voiceplane.local" \
      -e "VOICEPLANE_ADMIN_PASSWORD=${admin_pw}" \
      -e "VOICEPLANE_RUNNER_IMAGE=${runner_image}" \
      -e "VOICEPLANE_SINK_URL=http://127.0.0.1:18081" \
      -v "${dash_dir}:/work" -w /work \
      "mcr.microsoft.com/playwright:v${pw_version}-noble" \
      npx playwright test \
        e2e/login.spec.ts \
        e2e/navigation.spec.ts \
        e2e/agents.spec.ts \
        e2e/agents-ops.spec.ts \
        e2e/secrets.spec.ts \
        e2e/api-keys.spec.ts \
        e2e/organizations.spec.ts \
        e2e/users-and-scim.spec.ts \
        e2e/users-admin.spec.ts \
        e2e/webhooks.spec.ts \
        e2e/sip.spec.ts \
        e2e/sip-trunks.spec.ts \
        e2e/playground-call-controls.spec.ts \
        e2e/global.spec.ts || rc=$?

    if [ "${rc}" -eq 0 ]; then
      echo "==> Running Playwright Dex OIDC + Keycloak SAML UI login suite..."
      docker run --rm --init --ipc=host --network host \
        -u "$(id -u):$(id -g)" -e HOME=/tmp -e CI=1 \
        -e "VOICEPLANE_UI_URL=http://localhost:8000" \
        -e "VOICEPLANE_ADMIN_EMAIL=admin@voiceplane.local" \
        -e "VOICEPLANE_ADMIN_PASSWORD=${admin_pw}" \
        -v "${dash_dir}:/work" -w /work \
        "mcr.microsoft.com/playwright:v${pw_version}-noble" \
        npx playwright test e2e/sso.spec.ts || rc=$?
    fi
    rm -rf "${dash_dir}/e2e/.results" "${dash_dir}/e2e/.auth" 2>/dev/null || true
  fi

  local p
  for p in "${pf_pids[@]:-}"; do
    kill "${p}" 2>/dev/null || true
  done
  [ "${rc}" -eq 0 ] || return "${rc}"

  if [ "${SKIP_UPGRADE_ROLLBACK_E2E:-0}" != "1" ]; then
    echo "==> Verifying Helm upgrade (pre-upgrade PostgreSQL migrations Job) + helm test + rollback..."
    local kc_cert
    kc_cert="$(cat "${kc_cert_file}")"
    local pre_rev
    pre_rev="$(helm history voiceplane -n voiceplane-system --max 1 -o json \
      | python3 -c "import json,sys; print(json.load(sys.stdin)[0]['revision'])")"

    helm upgrade voiceplane "${root_dir}/charts/voiceplane" \
      --namespace voiceplane-system \
      -f "${values_file}" \
      -f "${infra_file}" \
      --set-string "gateway.auth.saml.idpX509Cert=${kc_cert}" \
      --set-string "gateway.podAnnotations.voiceplane-cloud-e2e-upgrade=rev2" \
      --wait --timeout "${helm_timeout}"
    helm test voiceplane -n voiceplane-system

    echo "    Rolling back Voiceplane release to revision ${pre_rev}..."
    helm rollback voiceplane "${pre_rev}" \
      --namespace voiceplane-system \
      --wait --timeout "${helm_timeout}"
    helm test voiceplane -n voiceplane-system
    echo "    Upgrade + rollback verified cleanly!"
  fi
}
