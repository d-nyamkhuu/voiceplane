#!/usr/bin/env bash
# Helpers shared by the kind scripts (sourced, not run).

# Fills the API_SERVER_ARGS array with --set networkPolicy.apiServerCidrs[i]=<ip>/32 for the kind
# control plane: the default/kubernetes EndpointSlice addresses plus the Service clusterIP(s).
# productionGuard requires them explicitly (the chart no longer freezes discovered addresses into
# its NetworkPolicies). A kind control plane keeps its Docker IP for the life of the cluster.
api_server_cidr_args() {
  API_SERVER_ARGS=()
  local addrs ip i=0
  addrs="$(kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}') $(kubectl get service -n default kubernetes -o jsonpath='{.spec.clusterIPs[*]}')"
  for ip in ${addrs}; do
    case "${ip}" in
      *:*) API_SERVER_ARGS+=(--set "networkPolicy.apiServerCidrs[${i}]=${ip}/128") ;;
      *) API_SERVER_ARGS+=(--set "networkPolicy.apiServerCidrs[${i}]=${ip}/32") ;;
    esac
    i=$((i + 1))
  done
  if [ "${i}" -eq 0 ]; then
    echo "Could not read the Kubernetes API server addresses (kubectl get endpointslice -n default kubernetes)" >&2
    return 1
  fi
}

# Best-effort preload of a public image into the kind nodes. On Docker 29 with the containerd
# image store, `kind load docker-image` of a multi-arch image fails in
# `ctr images import --all-platforms` (the store holds only this platform's layers). The nodes
# then pull the image themselves, so a failure here only warns.
preload_public_image() {
  if [ "${SKIP_PRELOAD_PUBLIC:-0}" = "1" ]; then
    return 0
  fi
  local img="$1" cluster="$2"
  if ! docker image inspect "${img}" >/dev/null 2>&1; then
    if ! docker pull "${img}"; then
      echo "WARNING: could not pull ${img}; the kind nodes will pull it themselves." >&2
      return 0
    fi
  fi
  if ! kind load docker-image "${img}" --name "${cluster}"; then
    echo "WARNING: kind load docker-image ${img} failed (multi-arch image on the containerd image store?); the kind nodes will pull it themselves." >&2
  fi
  return 0
}

# On a fresh cluster the VoiceAgent CRD is brand new: the API server refuses VoiceAgents with
# "status unknown for quota" until the quota controller has counted them once (it resyncs
# about every 5 minutes). Waits up to 6 minutes; a cluster without the quota returns at once.
wait_agent_quota_counted() {
  local used
  kubectl -n voiceplane-agents get resourcequota voiceplane-tenant-quota >/dev/null 2>&1 || return 0
  for _ in $(seq 1 72); do
    used=$(kubectl -n voiceplane-agents get resourcequota voiceplane-tenant-quota \
      -o jsonpath='{.status.used.count/voiceagents\.voiceplane\.io}' 2>/dev/null || true)
    [ -n "${used}" ] && return 0
    sleep 5
  done
  echo "WARNING: the tenant ResourceQuota has not counted VoiceAgents yet; creates may get 403." >&2
}
