#!/usr/bin/env bash
# Browser (Playwright) end-to-end suite: clicks through the real dashboard of a running
# Voiceplane release. By default it targets the kind cluster that `make kind-e2e-enterprise`
# brings up on http://localhost:8000 and reads the bootstrap admin password from its Secret.
#
# Playwright runs inside the official image matching the locked @playwright/test version, so the
# host needs only Docker, kind, kubectl and python3: no Node.js (Playwright's own browser builds
# do not support every host distro). The dashboard's npm dependencies are installed inside that
# container too when they are missing.
# Set PLAYWRIGHT_LOCAL=1 to use locally installed browsers instead (`npx playwright install`).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
DASHBOARD_DIR="${ROOT_DIR}/dashboard"
RELEASE_NS="${RELEASE_NS:-voiceplane-system}"
export VOICEPLANE_UI_URL="${VOICEPLANE_UI_URL:-http://localhost:8000}"

if [ -z "${VOICEPLANE_ADMIN_PASSWORD:-}" ]; then
  VOICEPLANE_ADMIN_PASSWORD="$(kubectl -n "${RELEASE_NS}" get secret voiceplane-secrets \
    -o jsonpath='{.data.adminPassword}' | base64 -d)"
fi
export VOICEPLANE_ADMIN_PASSWORD
[ -n "${VOICEPLANE_ADMIN_PASSWORD}" ] || { echo "No admin password found" >&2; exit 1; }

export VOICEPLANE_SINK_URL="${VOICEPLANE_SINK_URL:-http://127.0.0.1:18081}"

echo "==> Running dashboard UI e2e against ${VOICEPLANE_UI_URL}"
if [ "${PLAYWRIGHT_LOCAL:-0}" = "1" ]; then
  cd "${DASHBOARD_DIR}"
  [ -d node_modules/@playwright/test ] || npm ci --ignore-scripts
  exec bash e2e/container-entry.sh "$@"
fi

# The container gets a kubeconfig for the kind cluster only (never the user's full kubeconfig)
# and the host's kubectl, so it can port-forward the webhook sink, Dex and Keycloak itself.
CLUSTER_NAME="${CLUSTER_NAME:-voiceplane}"
KIND_KUBECONFIG="$(mktemp)"
trap 'rm -f "${KIND_KUBECONFIG}"' EXIT
kind get kubeconfig --name "${CLUSTER_NAME}" > "${KIND_KUBECONFIG}"
KUBECTL_BIN="$(command -v kubectl)"

# The image tag must match the locked @playwright/test version (read without Node.js).
PW_VERSION="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["packages"]["node_modules/@playwright/test"]["version"])' "${DASHBOARD_DIR}/package-lock.json")"
# --network host: the kind port mapping listens on the host's 127.0.0.1.
docker run --rm --init --ipc=host --network host \
  -u "$(id -u):$(id -g)" -e HOME=/tmp -e CI="${CI:-}" \
  -e VOICEPLANE_UI_URL -e VOICEPLANE_ADMIN_PASSWORD -e VOICEPLANE_ADMIN_EMAIL -e VOICEPLANE_UI_TOUR \
  -e VOICEPLANE_SINK_URL -e VOICEPLANE_UI_EXPLORE -e KUBECONFIG=/kind/kubeconfig \
  -v "${KIND_KUBECONFIG}:/kind/kubeconfig:ro" -v "${KUBECTL_BIN}:/usr/local/bin/kubectl:ro" \
  -v "${DASHBOARD_DIR}:/work" -w /work \
  "mcr.microsoft.com/playwright:v${PW_VERSION}-noble" \
  bash -c '[ -d node_modules/@playwright/test ] || npm ci --ignore-scripts --no-audit --no-fund
           exec bash e2e/container-entry.sh "$@"' container-entry "$@"
