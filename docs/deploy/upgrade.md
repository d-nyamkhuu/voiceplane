# Upgrade

Upgrade the chart with the same values file you installed with. Read the
[changelog](https://github.com/d-nyamkhuu/voiceplane/blob/main/CHANGELOG.md) for the target version
first.

## Upgrade procedure

1. Apply the `VoiceAgent` CRD from the target version. Helm never updates CRDs on upgrade:

    ```bash
    kubectl apply -f https://raw.githubusercontent.com/d-nyamkhuu/voiceplane/v0.2.0/charts/voiceplane/crds/voiceagent-crd.yaml
    ```

2. Upgrade the release:

    ```bash
    helm upgrade voiceplane oci://ghcr.io/d-nyamkhuu/charts/voiceplane \
      --version 0.2.0 \
      --namespace voiceplane-system \
      -f values-prod.yaml \
      --wait
    ```

3. Watch the rollout and run `helm test voiceplane -n voiceplane-system`.

## What happens during an upgrade

### Migrations

On `helm upgrade` with PostgreSQL (or `helm template --is-upgrade`), the `<release>-gateway-migrations` pre-upgrade hook Job runs the Alembic migrations (`python -m voiceplane_gateway.migrations_runner`, new gateway image) before any new gateway pod starts. Chart-managed DB credentials (`gateway.databaseUrl` or bundled PostgreSQL without `existingSecret`) are passed in a temporary hook-owned Secret (`<release>-migrations-db`) so rotated credentials take effect during the hook; external Secrets (`gateway.databaseFromSecret`, `postgresql.auth.existingSecret`) are read directly. It has its own deadline (`gateway.migrationsJob.activeDeadlineSeconds`, 600 s): keep `helm upgrade --timeout` above it. On a fresh install, with SQLite, on the upgrade that first enables the bundled PostgreSQL, and in standard `helm template` renders (Argo CD / Flux, where `.Release.IsUpgrade` is false), the gateway runs them at startup instead, within `gateway.startupProbe` (180 s by default). Write migrations expand/contract (add, backfill, then drop in a later release) and build indexes `CONCURRENTLY`: old gateway pods keep running against the new schema during the rollout.

### Rollouts and live calls

With PostgreSQL (not SQLite), a terminating gateway pod first fails readiness and then waits for its proxied WebSocket and telephony calls to end. It waits up to `gateway.terminationGracePeriodSeconds - 15` s (600 s by default, so 585 s), then closes the calls that are left. Rolling updates use `maxUnavailable: 0`. LiveKit and Daily media do not pass through the gateway and are not affected. Raise the grace period towards your longest calls. Rollouts, scale-downs and node drains then take that long per pod.

### Node maintenance

The active-calls PDB (`pdb.activeAgents`, and the same PDB in every gateway-provisioned tenant namespace) keeps agent pods in a call from being evicted. A node drain therefore waits until the calls on that node end, which can take up to `maxDurationSeconds` (4 h at most). Upgrade node pools in low-traffic windows, cordon nodes ahead of time so no new calls land on them, or set `pdb.activeAgents.enabled: false` where drains must not wait.

### Upgrading without your values file

Pass `--reset-then-reuse-values`, not `--reuse-values`. `--reuse-values` re-applies the *previous chart's* values too: new settings are missing and removed keys come back, and the chart refuses them.

## Upgrading from chart 0.1.x

--8<-- "charts/voiceplane/README.md:upgrade-0-1"
