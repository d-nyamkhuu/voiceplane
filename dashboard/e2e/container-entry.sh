#!/usr/bin/env bash
# Entry point inside the Playwright container (see deploy/kind/scripts/kind-e2e-ui.sh).
# Starts the loopback port-forwards the UI suite needs from *inside* the container, so they are
# reachable whatever the Docker setup (Docker Desktop's host network is not the host's loopback).
# Needs KUBECONFIG pointing at a kubeconfig for the kind cluster only and a kubectl on PATH.
set -euo pipefail

PF_PIDS=()
cleanup() { for pid in "${PF_PIDS[@]:-}"; do kill "${pid}" 2>/dev/null || true; done; }
trap cleanup EXIT

port_open() { node -e "require('net').connect($1,'127.0.0.1').on('connect',()=>process.exit(0)).on('error',()=>process.exit(1))"; }

forward() { # <service> <local-port> <remote-port>
  if port_open "$2"; then return 0; fi
  if ! kubectl -n voiceplane-test-deps get svc "$1" >/dev/null 2>&1; then
    echo "    (no svc/$1 in voiceplane-test-deps; tests that need it will skip)"
    return 0
  fi
  kubectl -n voiceplane-test-deps port-forward --address 127.0.0.1 "svc/$1" "$2:$3" >/dev/null 2>&1 &
  PF_PIDS+=($!)
  for _ in $(seq 1 40); do port_open "$2" && return 0; sleep 0.25; done
  echo "    (port-forward to svc/$1 did not come up)"
}

if [ -n "${KUBECONFIG:-}" ] && command -v kubectl >/dev/null 2>&1; then
  forward webhook-sink 18081 8080
  forward dex 15556 5556
  forward keycloak 18080 8080
fi

npx playwright test "$@"
