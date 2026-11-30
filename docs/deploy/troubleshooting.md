# Troubleshooting

Common problems when installing and running the chart, and what to change. The
[Helm values reference](../reference/helm-values.md) describes every setting mentioned here.

## Install and upgrade

??? question "The install fails with `productionGuard: ...`"

    `platform.productionGuard` (on by default) refuses a render that would be insecure or would not
    behave the same twice. The message names the setting to change. The checks are listed under
    [Understanding `productionGuard`](index.md#understanding-productionguard). Do not turn the guard
    off on a real cluster; fix the setting it names instead.

??? question "The install fails with `Additional property ... is not allowed`"

    The chart validates values against `values.schema.json`. A misspelled key, or one that moved in
    a newer chart, fails instead of being ignored. Look the key up in the
    [values reference](../reference/helm-values.md). Keys removed in 0.2.0 fail with a message
    naming their replacement (see [Upgrade](upgrade.md#upgrading-from-chart-01x)).

??? question "`gateway.replicas > 1 requires an external database`"

    SQLite lives on a ReadWriteOnce volume, so only one gateway can use it. For more replicas or
    autoscaling, turn on the bundled PostgreSQL (`postgresql.enabled: true`) or set
    `gateway.databaseUrl` / `gateway.databaseFromSecret`. See
    [External services](external-services.md).

??? question "`helm upgrade` times out while the migrations run"

    With PostgreSQL, a pre-upgrade Job runs the database migrations before new gateway pods start.
    `helm upgrade --timeout` (5 minutes by default) must be at least
    `gateway.migrationsJob.activeDeadlineSeconds` (600 by default), or Helm gives up first. Pass a
    longer `--timeout`.

??? question "Removed keys come back after `helm upgrade --reuse-values`"

    `--reuse-values` re-applies the previous chart's values, including keys a new chart removed.
    Pass your values file, or use `--reset-then-reuse-values`.

??? question "Every `helm template` render generates new secrets"

    `helm template`, Argo CD and Flux render without cluster access, so the chart cannot look up the
    secrets it generated before. Set `platform.clientSideRender: true` and supply the credentials
    yourself, as described in [Secrets and GitOps](secrets-and-gitops.md).

## Networking

??? question "The gateway or operator crash-loops and cannot reach the Kubernetes API"

    The NetworkPolicies allow API traffic only to `networkPolicy.apiServerCidrs` on
    `networkPolicy.apiServerPorts`. Set both control-plane endpoints and the `default/kubernetes`
    Service ClusterIP there (see [Secrets and GitOps](secrets-and-gitops.md) for the `kubectl`
    commands that list them).

    On Cilium, `ipBlock` ignores in-cluster addresses by default. Where the API server runs on
    cluster nodes (self-hosted clusters, kind), set Cilium's `policyCIDRMatchMode` to include
    `nodes`. See the [prerequisites](index.md#prerequisites).

??? question "Calls connect but there is no audio"

    WebRTC media needs a direct UDP (or TCP) path from the client to LiveKit; HTTP routing alone is
    not enough. Check `livekit.clientUrl` is reachable from clients and pick one of the
    [networking modes](networking.md). On clouds whose load balancers reject Services that mix TCP
    and UDP (for example GKE), set `livekit.service.splitProtocols: true`. Clients behind
    restrictive NATs need a TURN relay (`coturn.enabled`, see
    [SIP, recording and TURN](telephony-and-recording.md)).

??? question "Agent pods are not created in a new namespace"

    The operator refuses to create agent pods in a namespace that lacks the
    `voiceplane-agents-isolation` NetworkPolicy (`VOICEPLANE_REQUIRE_NETWORK_POLICY`, on by default).
    Create projects through the gateway, which installs the policy, or label and prepare the
    namespace as described in [Security, auth & multi-tenancy](../security-and-auth.md).

## Agents and capacity

??? question "An agent shows `Degraded` and its pool does not fill"

    The tenant `ResourceQuota` (`tenantDefaults.resourceQuota`) is shared by every agent in a
    namespace. When it is used up, new pods cannot be created and the agent reports `Degraded`.
    Raise `pods`, `requests.cpu` and `requests.memory` together, or give large tenants their own
    namespace.

??? question "Warm pools stop refilling while the registry is down"

    With `agents.forceImagePullAlways: true` (the default), every agent pod start checks the image
    with the registry. Put a pull-through cache or mirror close to the cluster
    (`platform.mirrorRegistry`, see [Air-gapped install](air-gapped.md)).

??? question "A node drain waits for a long time"

    The active-calls PodDisruptionBudget (`pdb.activeAgents`) keeps agent pods in a call from being
    evicted, so a drain waits until the calls on that node end (up to 4 hours). Plan node maintenance
    in quiet hours, or set `pdb.activeAgents.enabled: false` if calls should not block drains.

## Still stuck?

Open an [issue](https://github.com/d-nyamkhuu/voiceplane/issues) with the chart version, your
values (without secrets) and the output of `helm status` and `kubectl get pods -A`.
