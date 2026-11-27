# Voiceplane Helm Chart

Self-hosted Kubernetes control plane and media infrastructure chart for **Voiceplane** (`charts/voiceplane`).

## Prerequisites

- Kubernetes **>= 1.30** (required for `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy`)
- Helm **>= 3.14**
- Optional: Gateway API CRDs (`gateway.networking.k8s.io/v1`) if using `gateway.httpRoute.enabled: true`
- Optional: Prometheus Operator CRDs (`monitoring.coreos.com/v1`) if using `observability.serviceMonitor` / `prometheusRule`

## Dependencies

Redis, PostgreSQL and LiveKit come from their own charts, vendored under `charts/` and pinned by `Chart.lock`. Settings for each one go under a key named after the dependency. They are passed to that chart unchanged, so its own `values.yaml` documents every option:

| Key | Chart | Default | Role |
|---|---|---|---|
| `valkey` | [valkey-io/valkey 1.0.0](https://valkey.io/valkey-helm/) | on | Sessions, revocations, live-call routing (persistent, AOF). `valkey.enabled: false` + `redis.externalUrl` for your own Redis. |
| `postgresql` | `charts/postgresql` (bundled, see below) | off | Gateway database. Needed for `gateway.replicas > 1` unless you set `gateway.databaseUrl`. |
| `livekit-server` | [livekit/livekit-server 1.9.0](https://github.com/livekit/livekit-helm) | on | WebRTC SFU. |
| `egress` | [livekit/egress 1.8.4](https://github.com/livekit/livekit-helm) | off | Call recording to S3 / GCS. |

`charts/postgresql` keeps the [Bitnami postgresql chart](https://github.com/bitnami/charts/tree/main/bitnami/postgresql)'s layout and value names (`auth.*`, `primary.*`, `<release>-postgresql` Secret with keys `password` / `postgres-password`). It runs the official `docker.io/library/postgres` image, so it does not depend on Bitnami images or the `bitnami/common` library.

LiveKit publishes no SIP chart, so the SIP bridge is a template of this chart. Its `sip.*` values follow the official livekit-server / egress layout: `replicaCount`, `image.repository` / `tag` / `pullPolicy`, `podHostNetwork`, `terminationGracePeriodSeconds`, `podSecurityContext` / `securityContext`, and a `sip.sip` block passed through as livekit/sip's [`config.yaml`](https://github.com/livekit/sip#config). The chart fills in `ws_url` and `redis`, and gives the bridge `api_key` / `api_secret` as the `LIVEKIT_API_KEY` / `LIVEKIT_API_SECRET` env it reads them from. Readiness uses the health endpoint and liveness a TCP check (`sip.readinessProbe` / `sip.livenessProbe` override them).

Every image in this chart (operator, gateway, dashboard, coturn, SIP) is set with `image.repository`, `image.tag`, `image.pullPolicy` and an optional `image.digest`. The digest replaces the tag for this chart's own images (whose empty tag means the chart appVersion) and is appended as `tag@digest` for coturn and SIP.

The dependencies are committed (`charts/*.tgz`). After changing a version in `Chart.yaml`, run:

```bash
helm dependency update charts/voiceplane
```

`make helm-lint` checks that the vendored archives still match `Chart.lock`.

### Release name and literal values

The official `livekit-server` and `egress` charts write their `livekit:` / `egress:` blocks into a ConfigMap without templating, so they cannot refer to this release. The values below are therefore literals:

- `livekit-server.livekit.webhook.urls` (the gateway)
- `livekit-server.livekit.redis` / `egress.egress.redis` (the Valkey address and password)
- `egress.egress.ws_url`, `egress.egress.api_key` / `api_secret`

The defaults fit a release named **`voiceplane`**. For any other name, or once SIP, egress or several LiveKit replicas need Redis, the render fails and prints the exact value to set. For example:

```text
livekit.webhookEnabled=true: set livekit-server.livekit.webhook.urls to ["http://acme-gateway:8000/internal/livekit/webhook"] (the gateway of this release)
```

The trade-offs:

- **Plaintext in ConfigMaps.** With SIP, egress or `livekit-server.replicaCount > 1`, the Redis password sits in the `<release>-livekit-server` ConfigMap. With egress it also sits in `<release>-egress`, together with the LiveKit API secret. Keep ConfigMap `get`/`list` in the release namespace as tight as Secret access. Without egress, the LiveKit API secret never reaches a ConfigMap: livekit-server reads it from the `<release>-livekit-keys` key-file Secret this chart renders.
- **One value, several places.** Those literals become the source of truth: `redis.password` and `livekit.apiSecret` may be left empty, and are then taken from them.

### Rotating credentials

This chart's own pods (gateway, operator, dashboard, SIP, coturn) carry per-component Secret checksums and roll when a credential they read changes. The dependency charts cannot see those checksums:

- **Valkey** reads its password from `<release>-valkey-auth` at start-up and does not roll when `redis.password` changes.
- **livekit-server** mounts its key file with `subPath`, which never refreshes, so it does not roll when `livekit.apiSecret` changes. It does roll when its `livekit:` block changes (a new Redis password literal).

After rotating either credential, restart them yourself:

```bash
kubectl -n voiceplane-system rollout restart deploy/voiceplane-valkey deploy/voiceplane-livekit-server
```

## Quick Install (Cluster with Access)

When installing directly with `helm upgrade --install`, the chart generates strong random credentials. They stay stable across upgrades through a Kubernetes `Secret` lookup. It also discovers the Kubernetes API server `EndpointSlice` IPs and the `default/kubernetes` Service VIP for the egress NetworkPolicies:

```bash
helm upgrade --install voiceplane charts/voiceplane \
  --namespace voiceplane-system \
  --create-namespace \
  --set gateway.publicUrl="https://voiceplane.example.com" \
  --set livekit.clientUrl="wss://livekit.example.com"
```

The install notes print the admin password command, the dashboard URL and the API server endpoints the NetworkPolicies were built from. Pin those endpoints with `networkPolicy.apiServerCidrs` so a later control-plane IP change does not cut the gateway and operator off. Check the release with:

```bash
helm test voiceplane -n voiceplane-system
```

Give each release its own `platform.agentsNamespace`. The chart refuses an agents namespace that another release owns.

## Upgrading from chart 0.1.x

0.2.0 moves the infrastructure onto the dependency charts and renames keys. The render fails on every old key and says where it went:

| 0.1.x | 0.2.0 |
|---|---|
| `global.agentsNamespace`, `productionGuard`, `clientSideRender`, `imageRegistry`, `mirrorRegistry`, ... | `platform.*` (`global.imagePullSecrets` stays) |
| `redis.enabled`, `redis.image`, `redis.persistence`, `redis.resources` | `valkey.*` |
| `livekit.enabled`, `replicas`, `image`, `hostNetwork`, `rtc*`, `nodeIp`, `resources` | `livekit-server.*` (`enabled`, `replicaCount`, `image`, `podHostNetwork`, `livekit.rtc.*`) |
| `livekitEgress.*` | `egress.*` |
| `livekitSip.enabled`, `replicas`, `image` / `imageDigest`, `hostNetwork`, `service.sipNodePort` | `sip.enabled`, `sip.replicaCount`, `sip.image.repository` / `tag` / `digest`, `sip.podHostNetwork`, `sip.service.nodePort` |
| `livekitSip.sipPort`, `rtpPortRangeStart` / `rtpPortRangeEnd`, `useExternalIp` | `sip.sip.sip_port`, `sip.sip.rtp_port` (`"10000-10100"`), `sip.sip.use_external_ip` |
| `coturn.image: coturn/coturn:4.19.2`, `coturn.imageDigest` | `coturn.image.repository` / `tag` / `digest` / `pullPolicy` |
| Gateway database only through `gateway.databaseUrl` | also `postgresql.enabled: true` |

To keep the Valkey data, point the new Valkey at the PVC the old chart left behind (it had `helm.sh/resource-policy: keep`). Keep running it as the old chart's user (uid 999): the Valkey chart's default uid 1000 cannot reopen the old append-only files on volumes that ignore `fsGroup`, such as kind's local-path, and crash-loops with `Permission denied`:

```bash
helm upgrade voiceplane charts/voiceplane -n voiceplane-system -f values-prod.yaml \
  --set valkey.persistence.existingClaim=voiceplane-redis-data \
  --set valkey.podSecurityContext.runAsUser=999 \
  --set valkey.securityContext.runAsUser=999
```

Keep those three settings in your values file for later upgrades.

Tenant namespaces created through the gateway (organizations) hold RoleBindings to the old ClusterRole names. The upgraded gateway adds bindings to the new names (`<release>-<namespace>-gateway-tenant` / `-operator-tenant`) in every `voiceplane.io/tenant=true` namespace at start-up. The old bindings then point at deleted ClusterRoles, grant nothing, and can be deleted.

When upgrading without your values file, use `--reset-then-reuse-values` rather than `--reuse-values`. `--reuse-values` re-applies the old chart's values, including the removed keys.

The SIP objects keep their names (`<release>-livekit-sip`), so its LoadBalancer address survives the upgrade. The SIP Service now sets `externalTrafficPolicy: Local` (`sip.service.externalTrafficPolicy`), so the bridge sees carriers' own addresses instead of a node address after kube-proxy SNAT; on a LoadBalancer only nodes running the bridge then receive traffic. The SIP pod rolls once: it now gets `terminationGracePeriodSeconds: 3600` so a rollout drains active calls instead of cutting them after 30 seconds. livekit-server now rolls out one pod at a time (`livekit-server.deploymentStrategy`: `maxSurge: 0`, `maxUnavailable: 1`): its chart binds the RTC ports as hostPorts, so the default surge pod stayed Pending wherever every node already ran LiveKit (on a single node, every rollout).

With `sip.podHostNetwork` or `livekit-server.podHostNetwork` on, `networkPolicy.hostNetworkDiscovery` is on by default: on upgrade the operator gains cluster-wide read access to Nodes and CiliumNodes and starts maintaining `voiceplane-agents-host-network` NetworkPolicies in the tenant namespaces (and, with NetworkPolicy enabled, `voiceplane-host-network-*` in the release namespace), and an admission policy limits which NetworkPolicies it may write. Whoever runs `helm upgrade` must be allowed to grant that access. An existing `networkPolicy.hostNetworkCidrs` keeps working alongside; set `networkPolicy.hostNetworkDiscovery.enabled: false` to keep only the static list.

The old Redis and LiveKit Services had different names (`<release>-redis`, `<release>-livekit`). Internal clients are rewired automatically. Anything outside the chart that used them must move to `<release>-valkey` and `<release>-livekit-server` (port 80).

## Upgrading CRDs

By design, Helm installs `charts/voiceplane/crds/` on initial `helm install` only and never modifies or deletes CRDs during `helm upgrade`. Always apply the CRD manifest before upgrading the chart:

```bash
kubectl apply -f charts/voiceplane/crds/voiceagent-crd.yaml
helm upgrade voiceplane charts/voiceplane --namespace voiceplane-system -f values-prod.yaml
```

## Cloud WebRTC & SIP Media Networking Modes

WebRTC and SIP require reachable UDP/TCP media paths. Choose the mode that matches your cluster and cloud provider.

### Mode A — Single-Port UDP Mux (Default, Cloud LoadBalancer / NodePort Friendly)

By default, LiveKit multiplexes all WebRTC ICE/UDP sessions onto a single UDP port (`7882`), next to WebRTC/TCP fallback (`7881`) and WebSocket signaling (`7880`). `livekit.service` renders an extra exposure Service in front of the livekit-server pods:

```yaml
livekit:
  clientUrl: "wss://livekit.example.com"
  service:
    type: LoadBalancer # 7880/TCP, 7881/TCP and 7882/UDP on one cloud NLB

livekit-server:
  replicaCount: 2
  livekit:
    rtc:
      use_external_ip: true
    redis: # several replicas coordinate through Valkey (literal, see above)
      address: voiceplane-valkey:6379
      password: "<the redis password, 32+ chars>"
```

### Mode B — Host Network (High-Throughput Media, SIP RTP & Coturn Relay Ranges)

Cloud load balancers cannot forward tens of thousands of arbitrary UDP ports, such as `10000-10100` for SIP RTP or `49152-65535` for Coturn relays. Schedule the media components onto a dedicated public-IP node pool with the host network (`dnsPolicy: ClusterFirstWithHostNet` is set automatically):

```yaml
livekit-server:
  podHostNetwork: true
  livekit:
    rtc:
      use_external_ip: true
  nodeSelector:
    voiceplane.io/node-pool: media
  tolerations:
    - key: voiceplane.io/media
      operator: Equal
      value: "true"
      effect: NoSchedule

sip:
  enabled: true
  podHostNetwork: true
  sip:
    use_external_ip: true
  nodeSelector:
    voiceplane.io/node-pool: media

coturn:
  enabled: true
  hostNetwork: true
  tls:
    enabled: true
    secretName: coturn-tls-cert
  nodeSelector:
    voiceplane.io/node-pool: media
```

> **Host network and NetworkPolicy.** Most CNIs do not apply NetworkPolicy to host-network pods, so the policies the chart renders for these components are not enforced in Mode B. Protect the media nodes with cloud firewall / security-group rules. Their traffic also comes from, and is addressed to, the node, which the label-based policies do not match: a host-network SIP bridge (or livekit-server) could not reach the bundled Valkey, and a host-network livekit-server could not be reached by the gateway, agents, egress and SIP, nor send its webhooks to the gateway.
>
> The operator handles this by default (`networkPolicy.hostNetworkDiscovery.enabled: true`). It reads every node's addresses and keeps extra NetworkPolicies that allow exactly those addresses, on the affected traffic's own ports only (Redis, LiveKit signaling and RTC, SIP/RTP, gateway webhooks). The addresses come from:
>
> | Source | Covers |
> |---|---|
> | Node `InternalIP` | kindnet and other CNIs where host traffic keeps the node IP |
> | Calico node annotations (`IPv4VXLANTunnelAddr`; also read, untested: `IPv4IPIPTunnelAddr`, WireGuard, IPv6) | Calico, where host traffic to a pod on another node leaves with the tunnel address |
> | `CiliumNode` `spec.addresses` (`CiliumInternalIP`) | Cilium tunnel mode, where it leaves with `cilium_host`'s address |
>
> The policies sit next to the chart's and the gateway's (NetworkPolicies add up), so neither is edited: `voiceplane-host-network-*` in the release namespace, owned by the operator Deployment, and `voiceplane-agents-host-network` in every tenant namespace (applied before a namespace's first agent pod starts). Nodes that join, leave or get a new tunnel address are picked up at the next resync (`networkPolicy.hostNetworkDiscovery.resyncSeconds`, 15 s), without a `helm upgrade`. A SIP or LiveKit pod that starts before then (right after host network is turned on, or on a node that just joined) cannot reach Valkey yet and restarts until the policies are in place. If the node list cannot be read, the last addresses stay; with no addresses there is no policy, never a rule open to every source. Adjacent addresses are merged into exact blocks (consecutive node IPs become one entry). With `networkPolicy.enabled: false` only the tenant policy is kept, since the gateway isolates agents either way and the release namespace then has no policies to add to. Turning discovery off makes the operator delete its policies. On `helm uninstall` the release-namespace ones go with the operator Deployment; the tenant ones stay in the tenant namespaces with the rest of what the gateway put there (the agents namespace keeps its isolation policy too, `helm.sh/resource-policy: keep`), and `kubectl delete networkpolicy -A -l voiceplane.io/host-network-peers=true` removes them. List them with `kubectl get networkpolicy -A -l voiceplane.io/host-network-peers=true`. Tested on 3-node kind clusters with kindnet, Calico 3.33 (VXLAN) and Cilium 1.20 (tunnel, `policyCIDRMatchMode: [nodes, pods]`), without `hostNetworkCidrs`: host-network SIP on a different node from Valkey, and host-network livekit-server plus SIP (enterprise E2E and two-way-audio SIP calls). After a node was deleted and re-registered with a new tunnel address / CiliumInternalIP, the policies followed and calls worked without a `helm upgrade`; with discovery off, SIP timed out reaching Redis. Also on kindnet: a namespace created through the gateway (`POST /v1/projects`) had its policy within seconds; with `networkPolicy.enabled: false` only the tenant policies stayed, the agents isolation policies stayed too, and agents and SIP calls kept working; after `helm uninstall` the release-namespace policies were garbage-collected and the tenant ones stayed. (kindnet matches a host-network pod by its labels, so there agents reach LiveKit even without the tenant policy.)
>
> The operator then gains read access to Nodes, CiliumNodes and its own Deployment (the owner of the release-namespace policies; while it cannot be read, no policies are written or removed), and write access to these policies by name only (an admission policy limits create, which RBAC cannot restrict by name). Cilium also needs `policyCIDRMatchMode` to include `nodes`, a cluster-wide Cilium setting; without it Cilium ignores node addresses in any NetworkPolicy. Calico and Cilium always let a node's own host traffic into its local pods, so a single-node test does not show whether this works across nodes. Anything else running on a node's own network reaches those ports too (Redis keeps its password).
>
> `networkPolicy.hostNetworkCidrs` adds static CIDRs to the same rules, rendered by Helm (also with `helm template`), alongside the discovered addresses or instead of them with `hostNetworkDiscovery.enabled: false`. A static list needs the node subnet plus, on Calico, each node's tunnel `/32` and, on Cilium, each node's `CiliumInternalIP` `/32`, and those change when nodes are replaced. The install notes warn when a component uses the host network with neither.

### Mode C — External LiveKit or Non-LiveKit Transports (`livekit-server.enabled: false`)

Disable the bundled LiveKit server to connect to an external LiveKit cluster or LiveKit Cloud, or to run pure SmallWebRTC, Daily, WebSocket or direct SIP deployments:

```yaml
# Option C1: external LiveKit Cloud
livekit-server:
  enabled: false
livekit:
  clientUrl: "wss://my-project.livekit.cloud"
  internalUrl: "wss://my-project.livekit.cloud"
  apiKey: "APIxxxxxxxxxxxx"
  apiSecret: "<32+ char LiveKit secret>" # or livekit.existingSecret

# Option C2: no LiveKit at all (no LiveKit keys required, even in clientSideRender)
livekit-server:
  enabled: false
```

## Bundled PostgreSQL

```yaml
postgresql:
  enabled: true
  auth:
    existingSecret: "" # or your Secret with keys "password" and "postgres-password"
  primary:
    persistence:
      size: 20Gi
gateway:
  replicas: 2
  recordingStorage: # several replicas need a shared recording store
    backend: s3
    s3:
      bucket: voiceplane-recordings
```

The gateway connects with a password-free `DATABASE_URL` and reads the password from the `<release>-postgresql` Secret (`VOICEPLANE_DATABASE_PASSWORD`). The password therefore never appears in a pod spec. PostgreSQL itself reads its passwords from files (`POSTGRES_PASSWORD_FILE`).

## Call Recording (Egress)

```yaml
egress:
  enabled: true
  egress:
    api_secret: "<the LiveKit API secret, 32+ chars>"
    redis:
      address: voiceplane-valkey:6379
      password: "<the redis password, 32+ chars>"
    storage:
      s3:
        bucket: voiceplane-recordings
        region: us-east-1
  serviceAccount: # rendered by this chart, token not mounted
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/voiceplane-egress
livekit-server:
  livekit:
    redis:
      address: voiceplane-valkey:6379
      password: "<the same redis password>"
```

The egress chart mounts no volumes, so egress runs with a writable root filesystem, unlike the other components. Without IRSA / Workload Identity, put `access_key` / `secret` (S3) or `credentials_json` (GCS) under `egress.egress.storage`. They then live in the egress ConfigMap.

## Private Registries

`global.imagePullSecrets` takes a list of **Secret name strings** (not `{name: ...}` maps). They are propagated to the control-plane pods and to operator-managed agent pods. `platform.imageRegistry` / `platform.mirrorRegistry` rewrite this chart's images only. With `platform.mirrorRegistry` set, the render asks you to point each dependency's image at the mirror as well (`valkey.image.registry`, `livekit-server.image.repository`, ...):

```yaml
platform:
  mirrorRegistry: registry.internal.corp/mirror
global:
  imagePullSecrets:
    - corp-registry-creds
valkey:
  image:
    registry: registry.internal.corp/mirror
livekit-server:
  image:
    repository: registry.internal.corp/mirror/livekit/livekit-server
```

Coturn and SIP are rewritten by `platform.mirrorRegistry` like this chart's own images.

## GitOps / Client-Side Rendering (`helm template`, Argo CD, Flux)

`helm template` and client-side GitOps renderers cannot call `lookup`. With `platform.productionGuard: true`, explicitly declare `platform.clientSideRender=true` and provide stable secrets and API server CIDRs:

```bash
helm template voiceplane charts/voiceplane \
  --namespace voiceplane-system \
  --set platform.clientSideRender=true \
  --set gateway.existingSecret=voiceplane-app-secrets \
  --set "networkPolicy.apiServerCidrs[0]=<APISERVER_IP>/32" \
  --set livekit.apiSecret="<32+ char secret>" \
  --set redis.password="<32+ char secret>"
```

`gateway.proxySharedSecret` then comes from `gateway.existingSecret` (key `proxySharedSecret`). The LiveKit API key defaults to `livekit-server.livekit.webhook.api_key` (`voiceplane`). With `livekit.existingSecret`, the chart cannot read the key offline to build the livekit-server key file. Provide that Secret yourself and name it in `livekit-server.storeKeysInSecret.existingSecret`. The render says so.

## Values Schema

`values.schema.json` types every key of this chart, rejects unknown top-level keys and checks enums (service types, `gateway.auth.mode`, recording backends). It is generated from `values.yaml`:

```bash
python scripts/gen_values_schema.py
```

The dependency sections are checked by their own charts' schemas. Cross-field and release-dependent rules live in `templates/validate.yaml`.

## Key Value Sections

| Section | Purpose |
|---|---|
| `nameOverride` / `fullnameOverride` | Rename this chart's resources (the dependencies follow their own `fullnameOverride`). |
| `global.imagePullSecrets` | Pull secrets (list of Secret name strings) for every pod, including agent pods. |
| `platform.*` | `agentsNamespace`, `productionGuard`, `clientSideRender`, `imageRegistry`, `mirrorRegistry` (air-gap), `allowLocalDevImages`. |
| `tenantDefaults.*` | Default `ResourceQuota` (CPU/RAM/ephemeral-storage/GPU/CRD count) and `LimitRange` applied to every tenant namespace. |
| `agents.*` | Allowlists for `allowedServiceAccounts`, `allowedTolerationKeys`, `allowedNodeSelectorKeys`, and `forceImagePullAlways`. |
| `operator.*` | Replicas (`> 1` requires `leaderElection: true`), `leaderElection` (`Lease` HA), image, metrics port, resources, scheduling (`nodeSelector`, `affinity`, `tolerations`, `topologySpreadConstraints`, `priorityClassName`, `podLabels`, `podAnnotations`). |
| `gateway.*` | Replicas, `terminationGracePeriodSeconds`, `existingSecret` (application keys and `proxySharedSecret`), `databaseUrl` / `databaseFromSecret`, `recordingStorage` (filesystem; S3 with static keys or the AWS credential chain; GCS with Workload Identity or a key file), `serviceAccount.annotations` (IRSA), `extraEnv` / `extraVolumes` / `extraVolumeMounts`, `auth` (local, OAuth2/OIDC, SAML 2.0, SCIM 2.0), `httpRoute`, `ingress`, `turn`, `sipDefault*`, `moq*`, scheduling. |
| `dashboard.*` | React + Vite unprivileged Nginx SPA (`readOnlyRootFilesystem`), replicas, service, `cspConnectSrc`, scheduling. |
| `redis.*` | Client settings: `password` / `existingSecret` (the bundled Valkey's password too), or `externalUrl` (credential-free `redis://` / `rediss://`) + `username` for your own Redis. |
| `valkey.*` | The Valkey dependency (persistence, replication / Sentinel + HAProxy, resources, ...). |
| `postgresql.*` | The bundled PostgreSQL dependency. |
| `livekit.*` | Client and exposure settings: `clientUrl`, `internalUrl`, `apiKey` / `apiSecret` / `existingSecret`, `webhookEnabled`, the exposure `service`, `httpRoute`. |
| `livekit-server.*`, `egress.*` | The LiveKit server and egress dependencies. |
| `coturn.*` | TURN/TURNS REST API relay. `coturn.existingSecret` takes the TURN secret from your own Secret. |
| `sip.*` | PSTN/SIP bridge (livekit/sip), laid out like the official LiveKit charts; `sip.sip` is its `config.yaml`. Metrics go to the cluster-internal `<release>-livekit-sip-metrics` Service, never the public SIP Service. |
| `observability.*` | `defaultOtlpEndpoint`, `serviceMonitor` (`labels`, `interval`, `scrapeTimeout`), `prometheusRule` (`labels`), `grafanaDashboard`. |
| `networkPolicy.*` | Release-namespace default-deny plus per-component policies (including the dependencies' pods), tenant isolation, DNS egress (`dns.nodeLocalCidrs` for NodeLocal DNSCache), `apiServerCidrs`, `allowedEgressCidrs`, `livekitEgressAllowedEgressCidrs`, `hostNetworkDiscovery` (operator-maintained node-address policies for host-network SIP / livekit-server, on default) and `hostNetworkCidrs` (static node CIDRs for the same rules). |
| `pdb.*` | Protects both `active` and `draining` voice call pods (`maxUnavailable: 0`) and HA Gateway pods. |

For full production configuration examples, see [docs/deployment.md](../../docs/deployment.md) and [values.yaml](values.yaml).
