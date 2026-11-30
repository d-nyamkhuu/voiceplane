# Production Deployment Guide

Voiceplane ships as a hardened Helm chart in [`charts/voiceplane`](https://github.com/d-nyamkhuu/voiceplane/tree/main/charts/voiceplane) targeting Kubernetes **>= 1.30**. By default, `platform.productionGuard: true` validates security posture at render time and refuses misconfigured installs.

---

## Prerequisites

- **Kubernetes >= 1.30** with `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy` enabled.
- **CNI supporting `NetworkPolicy`** (Cilium, Calico, Antrea, etc.) to enforce tenant pod egress isolation. On Cilium, `ipBlock` ignores in-cluster IPs by default. Where the API server runs on cluster nodes (self-hosted, as on kind), the `networkPolicy.apiServerCidrs` rule then matches nothing and the gateway cannot reach the Kubernetes API: set Cilium's `policyCIDRMatchMode` to include `nodes`, and `pods` if a `*AllowedEgressCidrs` list names in-cluster pod or Service ranges. Cilium marks this option beta and recommends leaving it off unless needed.
- **PostgreSQL** if running more than 1 Gateway replica: the bundled one (`postgresql.enabled: true`) or your own (`gateway.databaseUrl` / `databaseFromSecret`). The chart rejects `gateway.replicas > 1` with SQLite on a `ReadWriteOnce` PVC.
- **A default StorageClass** (or `valkey.persistence.storageClass` / `existingClaim`). The bundled Valkey (the [official Valkey chart](https://valkey.io/valkey-helm/), under `valkey:`) always runs on a PersistentVolumeClaim with AOF. It holds logout and account-disable revocations, SAML replay caches and live-call routing. Use `valkey.persistence.existingClaim` for a PVC you created, or `size` / `storageClass` for the one the chart creates (`<release>-valkey`, kept on uninstall). There is no emptyDir mode. For HA, use the Valkey chart's replication with Sentinel and HAProxy (`valkey.replica`, `valkey.sentinel`, `valkey.haproxy`), or set `redis.externalUrl` to a managed Valkey/Redis.
- **TLS termination** via Kubernetes Gateway API (`HTTPRoute`, recommended) or `Ingress`.

---

## Understanding `productionGuard`

With `platform.productionGuard: true` (the default), Helm fails the render if any of these checks fail:

1. **Weak or published credentials:** Any secret matching known dev defaults or shorter than the minimum length (32 chars for cryptographic secrets/keys, 12 chars for admin password).
2. **Insecure switches:** `gateway.auth.mode=optional`, `platform.allowInsecureDefaults=true`, `rbac.admissionPolicy.enabled=false`, or setting `platform.agentsNamespace` to a reserved namespace (`kube-system`, `default`, release namespace).
3. **Unqualified or mutable first-party images:** Gateway, Operator, Dashboard, and default Runner images must include a registry host and must not use `dev`/`latest` tags without a `sha256:` digest (kind overrides this with `platform.allowLocalDevImages: true`).
4. **Open SSO self-registration with elevated role:** Enabling OAuth2/SAML with `allowOpenRegistration: true` and `defaultRole != viewer`.
5. **Non-deterministic client-side renders:** Rendering without cluster access (`helm template`, Argo CD, Flux) without `platform.clientSideRender=true` plus explicit `gateway.existingSecret`, `networkPolicy.apiServerCidrs`, and infrastructure secrets.

---

## Standard Production Install (`values-prod.yaml`)

### 1. Create the Application Secret (`gateway.existingSecret`)

Use External Secrets Operator, Sealed Secrets, or Vault to create `voiceplane-app-secrets` in `voiceplane-system` with these keys:

| Key | Required | Notes |
|---|---|---|
| `jwtSecret` | Yes | >= 32 random chars (user session JWT signing). |
| `sessionTokenSecret` | Yes | >= 32 random chars (one-time WS/session tokens). |
| `internalAuthSecret` | Yes | >= 32 random chars (cluster KDF master for Gateway ↔ Runner). |
| `proxySharedSecret` | Yes | >= 32 chars of `A-Z a-z 0-9 ._~+/=-` (Dashboard nginx → Gateway proxy auth). |
| `adminPassword` | If `localEnabled: true` | >= 12 chars (bootstrap admin password). |
| `databaseUrl` | If `databaseFromSecret: true` | `postgresql+asyncpg://user:pass@host:5432/voiceplane` |
| `telephonyAuthSecret` | Optional | >= 32 chars (shared secret for telephony webhooks/WS). |
| `oauth2ClientSecret` | Optional | >= 16 chars (OIDC client secret). |
| `scimBearerToken` | Optional | >= 32 chars (static SCIM 2.0 bearer token). |
| `dailyApiKey` | Optional | Daily.co REST API key. |
| `publicApiKeys` | Optional | Comma-separated static public API keys (`pk_...`, scoped by `gateway.staticKeyNamespaces`). |
| `privateApiKeys` | Optional | Comma-separated static private API keys (`sk_...`, scoped by `gateway.staticKeyNamespaces`). |

### 2. Configure `values-prod.yaml`

```yaml
platform:
  agentsNamespace: voiceplane-agents
  imageRegistry: ghcr.io/your-org

operator:
  replicas: 2
  leaderElection: true

gateway:
  replicas: 2
  # Or an HPA (needs PostgreSQL): autoscaling: {enabled: true, minReplicas: 2, maxReplicas: 10}
  # How long live proxied WebSocket / telephony calls survive a rollout or drain (minus 15 s).
  terminationGracePeriodSeconds: 1800
  publicUrl: "https://voiceplane.example.com"
  existingSecret: voiceplane-app-secrets
  databaseFromSecret: true
  # Per pod: replicas x (size + maxOverflow) must stay below the database's max_connections.
  dbPool:
    size: 5
    maxOverflow: 10
  persistence:
    enabled: false
  # Multi-replica / PostgreSQL deployments must store recordings in shared object storage (s3 or gcs).
  recordingStorage:
    backend: s3
    s3:
      bucket: voiceplane-recordings
      region: us-east-1
  auth:
    mode: enforced
    cookieSecure: true
    localEnabled: true
    adminEmail: "admin@example.com"
  httpRoute:
    enabled: true
    parentRefs:
      - name: main-gateway
        namespace: gateway-system
        sectionName: https
    hostnames:
      - voiceplane.example.com

livekit:
  clientUrl: "wss://livekit.example.com"
  httpRoute:
    enabled: true
    parentRefs:
      - name: main-gateway
        namespace: gateway-system
        sectionName: https
    hostnames:
      - livekit.example.com

livekit-server:
  livekit:
    rtc:
      use_external_ip: true

observability:
  defaultOtlpEndpoint: "http://otel-collector.monitoring.svc.cluster.local:4317"
  serviceMonitor:
    enabled: true
  prometheusRule:
    enabled: true
  grafanaDashboard:
    enabled: true

valkey:
  resources: # maxmemory = 75% of the limit, maxmemory-policy noeviction
    requests: {cpu: "1", memory: 4Gi}
    limits: {cpu: "2", memory: 4Gi}
  persistence:
    size: 10Gi # >= 2x the memory limit (AOF and its rewrite)

networkPolicy:
  # Required with productionGuard: the Kubernetes API endpoints (stable ranges) + the
  # default/kubernetes Service IP. Discovered addresses would be frozen into the policies.
  apiServerCidrs:
    - "10.0.0.0/28"
    - "172.20.0.1/32"
  # Permit the Gateway API controller in gateway-system to reach gateway :8000 (HTTPRoute)
  gatewayIngressPeers:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: gateway-system
  # Permit Gateway pods to reach external managed PostgreSQL (RDS) and Valkey/Redis (ElastiCache) CIDRs
  gatewayAllowedEgressCidrs:
    - "10.20.30.0/24"
  # ...and the bundled media components that use Redis too (release namespace is default-deny):
  livekitAllowedEgressCidrs:
    - "10.20.30.0/24"
  livekitSipAllowedEgressCidrs: # only when sip.enabled
    - "10.20.30.0/24"
  livekitEgressAllowedEgressCidrs: # only when egress.enabled
    - "10.20.30.0/24"

pdb:
  enabled: true
  gatewayMaxUnavailable: 10% # the default; or gatewayMinAvailable: 1
```

### 3. Install / Upgrade

> **Important on Upgrades (CRD Sync):** Helm intentionally does not update CustomResourceDefinitions in `crds/` during `helm upgrade`. Always apply the latest `VoiceAgent` CRD before running `helm upgrade`:

```bash
kubectl apply -f charts/voiceplane/crds/voiceagent-crd.yaml

helm upgrade --install voiceplane charts/voiceplane \
  --namespace voiceplane-system \
  --create-namespace \
  -f values-prod.yaml \
  --wait
```

From a tagged release instead of a clone, use the published OCI chart (its default images are the matching signed `ghcr.io/d-nyamkhuu/voiceplane/*` tags), and take the CRD from the same tag:

```bash
kubectl apply -f https://raw.githubusercontent.com/d-nyamkhuu/voiceplane/v0.2.0/charts/voiceplane/crds/voiceagent-crd.yaml

helm upgrade --install voiceplane oci://ghcr.io/d-nyamkhuu/charts/voiceplane \
  --version 0.2.0 \
  --namespace voiceplane-system \
  --create-namespace \
  -f values-prod.yaml \
  --wait
```

> **Migrations:** on `helm upgrade` with PostgreSQL (or `helm template --is-upgrade`), the `<release>-gateway-migrations` pre-upgrade hook Job runs the Alembic migrations (`python -m voiceplane_gateway.migrations_runner`, new gateway image) before any new gateway pod starts. Chart-managed DB credentials (`gateway.databaseUrl` or bundled PostgreSQL without `existingSecret`) are passed in a temporary hook-owned Secret (`<release>-migrations-db`) so rotated credentials take effect during the hook; external Secrets (`gateway.databaseFromSecret`, `postgresql.auth.existingSecret`) are read directly. It has its own deadline (`gateway.migrationsJob.activeDeadlineSeconds`, 600 s): keep `helm upgrade --timeout` above it. On a fresh install, with SQLite, on the upgrade that first enables the bundled PostgreSQL, and in standard `helm template` renders (Argo CD / Flux, where `.Release.IsUpgrade` is false), the gateway runs them at startup instead, within `gateway.startupProbe` (180 s by default). Write migrations expand/contract (add, backfill, then drop in a later release) and build indexes `CONCURRENTLY`: old gateway pods keep running against the new schema during the rollout.
>
> **Rollouts and live calls:** with PostgreSQL (not SQLite), a terminating gateway pod first fails readiness and then waits for its proxied WebSocket and telephony calls to end. It waits up to `gateway.terminationGracePeriodSeconds - 15` s (600 s by default, so 585 s), then closes the calls that are left. Rolling updates use `maxUnavailable: 0`. LiveKit and Daily media do not pass through the gateway and are not affected. Raise the grace period towards your longest calls. Rollouts, scale-downs and node drains then take that long per pod.
>
> **Node maintenance:** the active-calls PDB (`pdb.activeAgents`, and the same PDB in every gateway-provisioned tenant namespace) keeps agent pods in a call from being evicted. A node drain therefore waits until the calls on that node end, which can take up to `maxDurationSeconds` (4 h at most). Upgrade node pools in low-traffic windows, cordon nodes ahead of time so no new calls land on them, or set `pdb.activeAgents.enabled: false` where drains must not wait.

> **Upgrading without your values file:** pass `--reset-then-reuse-values`, not `--reuse-values`. `--reuse-values` re-applies the *previous chart's* values too: new settings are missing and removed keys come back, and the chart refuses them.
>
> **Upgrading from chart 0.1.x:** Redis, LiveKit and LiveKit Egress now come from their official charts (`valkey`, `livekit-server`, `egress`), and the `global.*` settings other than `imagePullSecrets` moved to `platform.*`. The render fails on each old key and names its replacement; the [chart README](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#upgrading-from-chart-01x) has the full table. To keep the Valkey data, set `valkey.persistence.existingClaim=<release>-redis-data` (the PVC the old chart kept), plus `valkey.podSecurityContext.runAsUser=999` and `valkey.securityContext.runAsUser=999` so Valkey can reopen the old files. Otherwise the new Valkey starts empty once, losing logout revocations, SAML replay caches and the routing of calls in progress, so schedule the upgrade outside call hours.

---

## Cloud WebRTC Networking Modes (A / B / C)

WebRTC media requires direct UDP reachability without symmetric kube-proxy port translation breaking ICE candidates. Choose one of three supported topologies depending on scale:

### Mode A: Single-Port UDP Mux + `LoadBalancer` *(Default — Recommended for EKS / GKE / AKS)*
By default, bundled LiveKit multiplexes all WebRTC ICE/RTP traffic onto a single UDP port (`7882/UDP`) plus TCP fallback (`7881/TCP`) exposed through a Kubernetes `LoadBalancer` Service:

```yaml
livekit:
  clientUrl: "wss://livekit.example.com"
  service:
    type: LoadBalancer # exposure Service: 7880/TCP, 7881/TCP and the 7882/UDP single-port mux
    splitProtocols: false # set true on GKE (GCP NLB rejects mixed TCP+UDP on one LoadBalancer)

livekit-server:
  livekit:
    rtc:
      use_external_ip: true
      tcp_port: 7881
      udp_port: 7882
```

This avoids opening wide ephemeral NodePort ranges on cloud load balancers while supporting hundreds of concurrent calls per SFU pod. On **GKE**, set `livekit.service.splitProtocols: true` (GCP's External Passthrough Network Load Balancer rejects mixed TCP+UDP Services): the chart then keeps TCP (`7880`, `7881`) on `<release>-livekit` and creates a separate UDP-only `<release>-livekit-udp` Service for `7882/UDP` (accepting extra `livekit.service.udpAnnotations`). The same `splitProtocols: true` option is available on `sip.service` (`<release>-livekit-sip` UDP + `<release>-livekit-sip-tcp` TCP) and `coturn.service` (`<release>-coturn` UDP + `<release>-coturn-tcp` TCP).

### Mode B: `hostNetwork: true` on Dedicated Media Nodes *(SIP / Coturn / Multi-Node LiveKit)*
When running **LiveKit SIP** (which requires a contiguous RTP UDP range such as `10000-20000/UDP`), **Coturn** TURN relays, or multi-node high-throughput **LiveKit** SFU pools, schedule media pods onto nodes with public Elastic/Static IPs using `hostNetwork: true` (`dnsPolicy: ClusterFirstWithHostNet` is set automatically):

```yaml
livekit-server:
  podHostNetwork: true
  livekit:
    rtc:
      use_external_ip: true

sip:
  enabled: true
  podHostNetwork: true

coturn:
  enabled: true
  hostNetwork: true
```

Most CNIs do not apply NetworkPolicy to host-network pods, so the policies the chart renders for these components are not enforced in Mode B. Protect the media nodes with cloud firewall / security-group rules. Their traffic also comes from, and is addressed to, the node, which the label-based policies do not match: a host-network SIP bridge (or livekit-server) could not reach the bundled Valkey, and a host-network livekit-server could not be reached by the gateway, agents, egress and SIP, nor send its webhooks to the gateway.

The operator handles this by default (`networkPolicy.hostNetworkDiscovery.enabled: true`). It reads every node's addresses and keeps extra NetworkPolicies that allow exactly those addresses, on the affected traffic's own ports only (Redis, LiveKit signaling and RTC, SIP/RTP, gateway webhooks). The addresses come from:

| Source | Covers |
|---|---|
| Node `InternalIP` | kindnet and other CNIs where host traffic keeps the node IP |
| Calico node annotations (`IPv4VXLANTunnelAddr`; also read, untested: `IPv4IPIPTunnelAddr`, WireGuard, IPv6) | Calico, where host traffic to a pod on another node leaves with the tunnel address |
| `CiliumNode` `spec.addresses` (`CiliumInternalIP`) | Cilium tunnel mode, where it leaves with `cilium_host`'s address |

The policies sit next to the chart's and the gateway's (NetworkPolicies add up), so neither is edited: `voiceplane-host-network-*` in the release namespace, owned by the operator Deployment, and `voiceplane-agents-host-network` in every tenant namespace (applied before a namespace's first agent pod starts). Nodes that join, leave or get a new tunnel address are picked up at the next resync (`networkPolicy.hostNetworkDiscovery.resyncSeconds`, 15 s), without a `helm upgrade`. A SIP or LiveKit pod that starts before then (right after host network is turned on, or on a node that just joined) cannot reach Valkey yet and restarts until the policies are in place. If the node list cannot be read, the last addresses stay; with no addresses there is no policy, never a rule open to every source. Adjacent addresses are merged into exact blocks (consecutive node IPs become one entry). With `networkPolicy.enabled: false` only the tenant policy is kept, since the gateway isolates agents either way and the release namespace then has no policies to add to. Turning discovery off makes the operator delete its policies. On `helm uninstall` the release-namespace ones go with the operator Deployment; the tenant ones stay in the tenant namespaces with the rest of what the gateway put there (the agents namespace keeps its isolation policy too, `helm.sh/resource-policy: keep`), and `kubectl delete networkpolicy -A -l voiceplane.io/host-network-peers=true` removes them. List them with `kubectl get networkpolicy -A -l voiceplane.io/host-network-peers=true`. Tested on 3-node kind clusters with kindnet, Calico 3.33 (VXLAN) and Cilium 1.20 (tunnel, `policyCIDRMatchMode: [nodes, pods]`), without `hostNetworkCidrs`: host-network SIP on a different node from Valkey, and host-network livekit-server plus SIP (enterprise E2E and two-way-audio SIP calls). After a node was deleted and re-registered with a new tunnel address / CiliumInternalIP, the policies followed and calls worked without a `helm upgrade`; with discovery off, SIP timed out reaching Redis. Also on kindnet: a namespace created through the gateway (`POST /v1/projects`) had its policy within seconds; with `networkPolicy.enabled: false` only the tenant policies stayed, the agents isolation policies stayed too, and agents and SIP calls kept working; after `helm uninstall` the release-namespace policies were garbage-collected and the tenant ones stayed. (kindnet matches a host-network pod by its labels, so there agents reach LiveKit even without the tenant policy.)

The operator then gains read access to Nodes, CiliumNodes and its own Deployment (the owner of the release-namespace policies; while it cannot be read, no policies are written or removed), and write access to these policies by name only (an admission policy limits create, which RBAC cannot restrict by name). Cilium also needs `policyCIDRMatchMode` to include `nodes`, a cluster-wide Cilium setting; without it Cilium ignores node addresses in any NetworkPolicy. Calico and Cilium always let a node's own host traffic into its local pods, so a single-node test does not show whether this works across nodes. Anything else running on a node's own network reaches those ports too (Redis keeps its password).

`networkPolicy.hostNetworkCidrs` adds static CIDRs to the same rules, rendered by Helm (also with `helm template`), alongside the discovered addresses or instead of them with `hostNetworkDiscovery.enabled: false`. A static list needs the node subnet plus, on Calico, each node's tunnel `/32` and, on Cilium, each node's `CiliumInternalIP` `/32`, and those change when nodes are replaced. The install notes warn when a component uses the host network with neither.

### Mode C: External LiveKit SFU or Non-LiveKit Transports (`livekit-server.enabled: false`)
If you use LiveKit Cloud, an existing dedicated SFU cluster, or run exclusively over SmallWebRTC/WHIP, WebSockets, Telephony Media Streams, or Daily, disable the bundled SFU and supply external credentials:

```yaml
# Option C1: External LiveKit Cloud / dedicated SFU (no in-cluster LiveKit Deployment)
livekit-server:
  enabled: false
livekit:
  clientUrl: "wss://your-project.livekit.cloud"
  internalUrl: "wss://your-project.livekit.cloud"
  apiKey: "APIxxxxxxxxxxxx"
  apiSecret: "<32+ char LiveKit secret>"

# Option C2: Pure SmallWebRTC / Daily / WebSocket / Telephony (no LiveKit keys needed)
livekit-server:
  enabled: false
```

---

## Network Policies

With `networkPolicy.enabled` (default) the release namespace is **default-deny** (`networkPolicy.defaultDeny: true`). Every bundled component has its own allow policy: gateway, operator, dashboard, livekit-sip and coturn, and, for the dependency charts' pods (matched by their chart's `app.kubernetes.io/name` and the release's `app.kubernetes.io/instance`), valkey (with its Sentinel and HAProxy pods), postgresql, livekit-server and egress. Media components accept traffic on their public ports from anywhere. Their egress reaches only the public internet, never private, metadata or reserved ranges, plus the in-cluster peers they need. LiveKit Egress may reach public HTTPS (S3/GCS) on TCP 443 only. PostgreSQL accepts only the gateway.

Private destinations must be listed explicitly:

- `networkPolicy.livekitSipAllowedEgressCidrs`: on-prem PBXs or SIP trunks in private ranges.
- `networkPolicy.livekitEgressAllowedEgressCidrs`: in-cluster or private S3-compatible storage (MinIO, RustFS).
- `networkPolicy.livekitAllowedEgressCidrs`: private WebRTC clients.
- `coturn.allowedPeerCidrs`: TURN relay peers, used when `coturn.allowClusterPeers` is true.

Any pod you add to the release namespace yourself needs its own NetworkPolicy, or set `networkPolicy.defaultDeny: false`. `helm test` pods get their own policy, and so does the pre-upgrade migrations Job (a hook NetworkPolicy created just before it).

`networkPolicy.apiServerCidrs` is required with `productionGuard`. The chart does not freeze render-time discovered API-server IPs into the gateway and operator policies, because a control-plane IP rotation (EKS, GKE, AKS) would then cut both off until the next upgrade. List the stable ranges: the control-plane endpoint subnet, or the private endpoint's CIDR, plus the `default/kubernetes` Service IP. If it is missing, the render fails and prints the addresses it discovered.

**GKE Dataplane V2 notes** (tested on 3-node GKE `v1.36` with Dataplane V2 + Workload Identity):
- **DNS:** GKE Dataplane V2 intercepts `kube-dns` queries via Cilium Local Redirect Policy and forwards them to `k8s-app: node-local-dns` pods in `kube-system`. The chart permits both `k8s-app: kube-dns` and `k8s-app: node-local-dns` (via `networkPolicy.dns.extraPodLabels`) on port 53 UDP/TCP out of the box.
- **`ipBlock` and in-cluster peers:** `networkPolicy.hostNetworkDiscovery` (`ipBlock` for node `InternalIP`s) works across nodes on GKE Dataplane V2. However, GKE's managed Cilium ignores `ipBlock` rules for in-cluster pod IPs, so if you need the gateway or SIP bridge to talk to workloads in another in-cluster namespace (such as an internal IdP or PBX pod), add a `NetworkPolicy` with a `namespaceSelector` / `podSelector` rather than listing the pod CIDR in `*AllowedEgressCidrs`.

---

## GitOps Rendering (Argo CD / Flux / `helm template`)

Because offline template rendering has no Kubernetes API access (`lookup` returns empty), set `platform.clientSideRender: true` and supply:
- `networkPolicy.apiServerCidrs` — discover both the control-plane endpoints (`kubectl get endpointslice -n default kubernetes -o jsonpath='{.endpoints[*].addresses[*]}'`) and the `default/kubernetes` Service ClusterIP (`kubectl get svc -n default kubernetes -o jsonpath='{.spec.clusterIPs[*]}'`), then pin the stable ranges where applicable.
- `gateway.existingSecret`
- `proxySharedSecret` as a key of `gateway.existingSecret`, and each other infrastructure credential either from its component's Secret (`redis.existingSecret`, `livekit.existingSecret`, `coturn.existingSecret`; see [Pre-Created Credential Secrets](#pre-created-credential-secrets)) or as an explicit value stored encrypted via SOPS / Sealed Secrets: `livekit.apiSecret` (the API key defaults to `livekit-server.livekit.webhook.api_key`), `redis.password`, and `coturn.sharedSecret` (if `coturn.enabled: true`). The literals the livekit-server and egress charts need (`livekit-server.livekit.redis.password`, `egress.egress.api_secret`, ...) can stand in for `redis.password` / `livekit.apiSecret`. With `livekit.existingSecret`, also create the livekit-server key file Secret yourself and set `livekit-server.storeKeysInSecret.existingSecret`.

---

## External Services (Redis, PostgreSQL, S3, LiveKit)

Every stateful dependency can live outside the chart. This chart's own components read credentials only from Kubernetes Secrets: nothing secret is rendered into their Deployments, ConfigMaps or argv. The exception is the official livekit-server and egress charts, which take the Redis password (and, for egress, the LiveKit API secret) as literal values in their ConfigMaps. See the [chart README](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#release-name-and-literal-values).

### Redis / Valkey (`redis.externalUrl`)

```yaml
valkey:
  enabled: false
redis:
  externalUrl: "rediss://master.voiceplane.abc123.use1.cache.amazonaws.com:6379/0"  # rediss:// = TLS
  username: "voiceplane"   # optional ACL user (Redis 6+ / ElastiCache RBAC)
  existingSecret: voiceplane-redis      # or redis.password (stored in the chart Secret)
  existingSecretPasswordKey: password
networkPolicy:
  gatewayAllowedEgressCidrs: ["10.20.0.0/24"]   # the Redis subnet, if private
  operatorAllowedEgressCidrs: ["10.20.0.0/24"]
  livekitAllowedEgressCidrs: ["10.20.0.0/24"]
```

- Set `valkey.enabled: false` together with `externalUrl`: the render refuses both a bundled Valkey and an external URL, and `valkey.enabled: false` without `externalUrl`.
- The URL must not contain credentials: it is plain env in the gateway and operator Deployments, so the render fails on `user:pass@`. The gateway and operator get the password as a separate Secret-backed variable, so it needs no URL escaping.
- SIP uses the same server: `rediss://` turns on TLS (certificate verified), and `username` and the password are passed through. livekit-server and egress need the same server as literals (`livekit-server.livekit.redis` / `egress.egress.redis`: `address`, `username`, `password`, `use_tls`), and the render prints the values to set.
- `rediss://` verifies the server against the public CA bundles in the images; a Redis whose certificate is signed by a private CA is not supported yet.

### Bundled PostgreSQL (`postgresql.enabled: true`)

`charts/postgresql` keeps the Bitnami postgresql chart's value names (`auth.*`, `primary.persistence.*`) on the official `postgres` image. The gateway connects with a password-free URL, and its password comes from the `<release>-postgresql` Secret (key `password`) or `postgresql.auth.existingSecret`. `gateway.databaseUrl` / `databaseFromSecret` must then stay empty.

- **GitOps:** PostgreSQL reads its passwords only at initdb, and a client-side render cannot keep generated ones stable. With `platform.clientSideRender`, set `postgresql.auth.existingSecret`, or both `auth.password` and `auth.postgresPassword` from an encrypted values file. Otherwise the render fails.
- **Connections:** the default `max_connections` is 100. Keep gateway replicas (or `autoscaling.maxReplicas`) × (`gateway.dbPool.size` + `maxOverflow`) + about 10 spare below it. Raise it with `postgresql.primary.extendedConfiguration: "max_connections = 300"`, which restarts PostgreSQL.
- **Production:** it is a single primary without backups. Prefer an external HA PostgreSQL (managed, or CloudNativePG) with PgBouncer in transaction mode.

### External PostgreSQL (`gateway.databaseUrl` / `gateway.databaseFromSecret`)

`databaseUrl` is stored in the chart Secret; `databaseFromSecret: true` reads key `databaseUrl` from `gateway.existingSecret` instead. For TLS with full certificate verification against a private CA, append `?ssl=verify-full` and give asyncpg the CA through `PGSSLROOTCERT`:

```yaml
gateway:
  databaseFromSecret: true   # databaseUrl: postgresql+asyncpg://vp:...@db.internal:5432/vp?ssl=verify-full
  extraVolumes:
    - name: db-ca
      secret: {secretName: voiceplane-db-ca}   # kubectl create secret generic voiceplane-db-ca --from-file=ca.crt
  extraVolumeMounts:
    - {name: db-ca, mountPath: /etc/voiceplane/db-ca, readOnly: true}
  extraEnv:
    - {name: PGSSLROOTCERT, value: /etc/voiceplane/db-ca/ca.crt}
```

`verify-full` always needs a CA file (asyncpg does not use the system trust store for it), including for managed databases: mount the provider's bundle (for example the RDS or Cloud SQL server CA) the same way. `?ssl=require` encrypts without verifying the server.

### S3 Call Recordings (`gateway.recordingStorage`)

```yaml
gateway:
  recordingStorage:
    backend: s3
    s3:
      bucket: voiceplane-recordings
      region: eu-west-1
      endpoint: ""        # set for MinIO, RustFS, Ceph, Cloudflare R2, ...
      existingSecret: ""  # static keys: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY (+ optional AWS_SESSION_TOKEN)
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/voiceplane-recordings   # IRSA
```

With `existingSecret` empty the gateway uses the standard AWS credential chain: IRSA, EKS Pod Identity, `AWS_*` variables from `gateway.extraEnv`, or the instance role, refreshing temporary credentials before they expire. It refuses to start when it finds none instead of sending unsigned requests. IRSA reaches the public STS endpoint through the default egress policy; EKS Pod Identity needs `networkPolicy.gatewayAllowedEgressCidrs: ["169.254.170.23/32"]`, and a private STS VPC endpoint needs its subnet listed there too. The role needs `s3:PutObject`, `s3:GetObject` and `s3:DeleteObject` on `arn:aws:s3:::<bucket>/<prefix>/*`.

### Google Cloud Storage Call Recordings (`gateway.recordingStorage.backend: gcs`)

```yaml
gateway:
  recordingStorage:
    backend: gcs
    gcs:
      bucket: voiceplane-recordings
      prefix: recordings
      existingSecret: ""   # empty = GKE Workload Identity; or a Secret with a service-account JSON key
      credentialsKey: credentials.json
  serviceAccount:
    annotations:
      iam.gke.io/gcp-service-account: voiceplane-recordings@my-project.iam.gserviceaccount.com
```

The gateway talks to the Cloud Storage JSON API with OAuth2 tokens and refreshes them before they expire. With `existingSecret` empty it uses Application Default Credentials, which on GKE means Workload Identity:

1. Enable Workload Identity Federation for GKE on the cluster and node pool.
2. Grant the identity `roles/storage.objectUser` on the bucket: either a Google service account that the Kubernetes ServiceAccount impersonates (`gcloud iam service-accounts add-iam-policy-binding GSA --role roles/iam.workloadIdentityUser --member "serviceAccount:PROJECT.svc.id.goog[voiceplane-system/voiceplane-gateway]"` plus the annotation above), or the Kubernetes ServiceAccount directly as a `principal://iam.googleapis.com/projects/NUMBER/locations/global/workloadIdentityPools/PROJECT.svc.id.goog/subject/ns/voiceplane-system/sa/voiceplane-gateway` member, with no annotation.
3. Nothing to open by hand: in this mode the chart's gateway egress policy allows exactly the GKE metadata server (`169.254.169.252/32` TCP 987-988 and `169.254.169.254/32` TCP 80, per GKE's network-policy guidance) and nothing else link-local. The gateway's SSRF guard still refuses metadata addresses in tenant-supplied URLs (webhooks, providers).

With `existingSecret` set, the key file is mounted read-only at `/var/run/secrets/voiceplane-gcs/` and the metadata server stays blocked. The gateway refuses to start when it finds no credentials. `endpoint` overrides `https://storage.googleapis.com` for Private Service Connect or an emulator (list a private host in `gateway.allowedInternalHosts`). Recordings are stored as `gs://<bucket>/<prefix>/<namespace>/<session>.<ext>`.

### LiveKit (`livekit-server.enabled: false`)

Point the gateway, SIP and Egress at your own LiveKit with `livekit.internalUrl` (in-cluster or private URL) and `livekit.clientUrl` (what browsers connect to), and give its API key and secret as `livekit.apiKey` / `livekit.apiSecret` or through `livekit.existingSecret`.

### Pre-Created Credential Secrets

Each credential can come from a Secret you create (External Secrets, Vault, SOPS) or one another tool already made, such as your managed Redis tooling or the LiveKit chart. Point the component at it and name the key; the chart then renders no copy of that credential and every consumer reads your Secret:

| Credential | Setting (key setting, default) | Used by | Rules |
|---|---|---|---|
| Dashboard → gateway proxy secret | `gateway.existingSecret` (key `proxySharedSecret`) | gateway, dashboard | 32+ of `A-Z a-z 0-9 . _ ~ + / = -` (nginx sends it in a quoted header) |
| Redis password | `redis.existingSecret` (`existingSecretPasswordKey`, `password`) | gateway, SIP; bundled Valkey (point `valkey.auth.usersExistingSecret` / `aclUsers.default.passwordKey` at it) | 32+ (bundled), 16+ (external); with it set an external Redis is always sent a password. livekit-server / egress still take it as a literal |
| LiveKit API key and secret | `livekit.existingSecret` (`existingSecretApiKeyKey` `apiKey`, `existingSecretApiSecretKey` `apiSecret`) | external LiveKit, gateway, SIP; bundled livekit-server through your key-file Secret (`livekit-server.storeKeysInSecret.existingSecret`) | key: letters, digits, `_`, `-`; secret 32+ |
| TURN shared secret | `coturn.existingSecret` (`existingSecretSharedSecretKey`, `sharedSecret`) | coturn, gateway | 32+ |

```yaml
redis:
  existingSecret: elasticache-auth      # created by your Redis tooling
  existingSecretPasswordKey: auth-token
livekit:
  existingSecret: livekit-keys
  existingSecretApiKeyKey: key
  existingSecretApiSecretKey: secret
```

No value may contain a newline. The matching values (`gateway.proxySharedSecret`, `redis.password`, `livekit.apiKey`/`apiSecret`, `coturn.sharedSecret`) must stay empty, and with cluster access `productionGuard` checks each Secret's key at install time. **Upgrading with `gateway.existingSecret`:** that Secret must now also hold `proxySharedSecret` (copy the current value from `<release>-secrets` to keep sessions undisturbed); `productionGuard` names the missing key. Once a component's Secret takes over, the chart deletes its own copy, so moving back to chart-managed credentials generates a new one (set the value explicitly to keep the old one). On `helm upgrade` with cluster access, the chart looks up each pre-created Secret and checksums the keys each workload consumes, so rotating an external Secret and running `helm upgrade` rolls the affected pods automatically. For out-of-band Secret rotations (without a `helm upgrade`) or offline/GitOps renders without cluster access, pods pick up the rotated value when they next restart; use a reloader (for example stakater/Reloader) or `kubectl rollout restart` to roll them automatically. The bundled Valkey and livekit-server roll in the same upgrade when `redis.password` or `livekit.apiSecret` changes, through a digest annotation on their pods (see [Rotating credentials](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#rotating-credentials)). The bundled Valkey reads its password from its mounted auth Secret (`<release>-valkey-auth`, holding only that password), livekit-server its keys from the mounted `<release>-livekit-keys` key file, and coturn its secret into a file on an in-memory volume, never from argv.

---

## Air-Gapped VPC Deployment (`platform.mirrorRegistry`)

To run completely offline without pulling from Docker Hub, GHCR, or public registries:

```yaml
platform:
  mirrorRegistry: "registry.internal.corp/voiceplane-mirror"
global:
  imagePullSecrets: ["internal-registry-creds"]
# The dependency charts' images are not rewritten: the render asks for each one.
valkey:
  image:
    registry: "registry.internal.corp/voiceplane-mirror"
livekit-server:
  image:
    repository: "registry.internal.corp/voiceplane-mirror/livekit/livekit-server"

gateway:
  # Allow outbound calls to on-prem LLM/STT/TTS/webhook hosts
  allowedInternalHosts: "vllm.internal.corp,whisper.internal.corp"

networkPolicy:
  # Allow agent pods to reach internal inference/PBX CIDRs (keep narrow, e.g. /32)
  allowedEgressCidrs:
    - "10.50.10.25/32"
  gatewayAllowedEgressCidrs:
    - "10.50.10.25/32"
```

Setting `platform.mirrorRegistry` rewrites this chart's images (Gateway, Operator, Dashboard, Runner base, Coturn, LiveKit SIP). It also passes `VOICEPLANE_DEFAULT_IMAGE_REGISTRY` to the Operator, so tenant agent pod images are transparently mirrored too. The dependency charts' images are configured in their own sections (`valkey.image`, `livekit-server.image`, `egress.image`, `postgresql.image`), and the render fails until the Valkey and livekit-server images point at the mirror.

---

## Optional Enterprise Add-Ons

### LiveKit SIP Trunking (`sip.enabled: true`)
Deploys `livekit/sip` wired to LiveKit and Redis on port `5060` + RTP range `10000-10100` (`sip.sip.sip_port` / `sip.sip.rtp_port`; `sip.sip` takes any other option of livekit/sip's `config.yaml`) for inbound/outbound PSTN calls (Twilio, Telnyx, Asterisk, FreeSWITCH). Manage inbound trunks, outbound trunks, dispatch rules, and outbound dialouts via the Dashboard (`SIP & Telephony`) or API: `/v1/sip/trunks` and `/v1/sip/outbound-trunks` require `admin`+ for the active namespace (`system_admin` cluster-wide), while `/v1/sip/dispatch-rules` and `/v1/agents/{name}/dialout` require `operator`+.

The SIP Service (`sip.service`, `LoadBalancer` by default, with `annotations` for your cloud's UDP load balancer; set `sip.service.splitProtocols: true` on GKE so UDP and TCP get separate single-protocol LoadBalancers) carries SIP signaling only, with `externalTrafficPolicy: Local` so the bridge sees the carrier's own address (trunk IP allow-lists depend on it). RTP goes to the pod itself, so a carrier or PBX outside the cluster needs `sip.podHostNetwork: true` (or routable pod IPs). On **GKE with Workload Identity** enabled, every node carries a fixed link-local metadata interface (`169.254.169.252/32`); when running `sip.podHostNetwork: true` with `sip.sip.use_external_ip: false` (private/VPC PBXs), set `sip.sip.local_net` to your node subnet (for example `"10.128.0.0/20"`) so `livekit/sip` binds the node's VPC IP instead of `169.254.169.252`. Tested with an external Asterisk behind MetalLB on kind: in the pod network the call dropped after about 8 seconds because the carrier's ACK went to the pod IP; with `sip.sip.nat_1_to_1_ip` set to the LoadBalancer address the call stayed up but the carrier's audio never reached the bridge. On the host network the call carried audio both ways and hung up cleanly. A rollout drains active calls for up to `sip.terminationGracePeriodSeconds` (3600). With `podHostNetwork` and one replica the chart uses `Recreate`; with more it rolls one pod at a time (`maxSurge: 0`), because a new pod cannot bind the node's SIP port while the old one drains. Set `sip.deploymentStrategy` to override. Readiness follows the bridge's health endpoint (`sip.sip.health_port`): above `max_cpu_utilization` (0.9 by default) it answers 429, and while draining 503, so the pod leaves the Service and new inbound INVITEs go to other replicas. With a single replica inbound calls fail until the load drops; LiveKit already refuses outbound calls to a loaded bridge (`503` from `CreateSIPParticipant`) whatever the probe. Liveness only checks the SIP port over TCP, so Kubernetes never restarts a busy or draining bridge. Override either with `sip.readinessProbe` / `sip.livenessProbe`, but never point liveness at the health endpoint.

### Opt-In Call Recording (`spec.observability.autoRecord` & `egress.enabled: true`)
Disabled by default, so no call audio is stored unless you opt in. Voiceplane supports two complementary opt-in recording modes:
1. **Transport-Agnostic Runner WAV Capture (`spec.observability.autoRecord: true` or `/start` `recordSession: true`):** Captures **16 kHz 16-bit mono** mixed caller + assistant WAV audio (capped at 20 MiB PCM / ~10.9 min per call in the runner; 25 MiB gateway upload limit) across **every** transport (LiveKit, SmallWebRTC, WebSocket, PSTN Telephony, SIP, Daily, MOQ) with in-browser playback and download via `GET /v1/sessions/{session_id}/recording/audio`. The runner uploads the WAV to the Gateway, which stores it in `gateway.recordingStorage` (the database keeps only metadata):
   - `backend: filesystem` (default) writes to `/data/recordings` on the Gateway pod. That is durable only as the SQLite PVC of a single replica.
   - `backend: s3` (any S3-compatible store) or `backend: gcs` (Google Cloud Storage, see above) is required with an external database or `gateway.replicas > 1`; otherwise `/data` is an `emptyDir` wiped on restart, or each replica serves only its own recordings. `productionGuard` refuses those combinations unless you set `gateway.recordingStorage.allowEphemeral: true` (only if you never record calls). For a private endpoint (MinIO, RustFS, Ceph), add its host to `gateway.allowedInternalHosts`.

   ```yaml
   gateway:
     recordingStorage:
       backend: s3
       s3:
         bucket: my-voiceplane-recordings
         region: us-east-1
         endpoint: ""            # empty = AWS S3; set for an S3-compatible store
         prefix: recordings
         existingSecret: recordings-s3-creds   # AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
   ```
2. **Cloud Bucket Archival via LiveKit Egress (`egress.enabled: true`):** Streams LiveKit room recordings directly to S3 or GCS through the [official egress chart](https://github.com/livekit/livekit-helm). Prefer IRSA / Workload Identity through `egress.serviceAccount.annotations` (this chart renders that ServiceAccount, without a mounted token; when configured for GCS without static credentials, the chart's egress NetworkPolicy allows only the GKE metadata server ports `169.254.169.252:987-988` and `169.254.169.254:80`). Static keys (`access_key` / `secret`, `credentials_json`) would sit in the egress ConfigMap:

```yaml
egress:
  enabled: true
  egress:
    api_secret: "<the LiveKit API secret>"      # literal, must match livekit.apiSecret
    redis:
      address: voiceplane-valkey:6379
      password: "<the redis password>"          # literal, must match redis.password
    storage:
      s3:
        bucket: my-voiceplane-recordings
        region: us-east-1
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/voiceplane-egress
livekit-server:
  livekit:
    redis:
      address: voiceplane-valkey:6379
      password: "<the redis password>"
```

Trigger audited recordings per session via `POST /v1/sessions/{session_id}/recording/start` and `/recording/{egress_id}/stop`.

### Bundled TURN Relay (`coturn.enabled: true`)
Deploys `coturn` configured with `use-auth-secret` (REST API ephemeral credentials — no static TURN user). The Gateway mints short-lived per-session TURN credentials (`VOICEPLANE_TURN_SHARED_SECRET`) for SmallWebRTC clients. Set `gateway.turn.urls` to your client-reachable `turn:`/`turns:` addresses.

---

## Observability & Alerting

- **Metrics Ports:** Gateway and Operator expose Prometheus `/metrics` on dedicated unrouted port `9090` (never exposed through Nginx/HTTPRoute).
- **Key Metrics:**
  - `voiceplane_operator_pool_pods{namespace, agent, state}`
  - `voiceplane_gateway_sessions_started_total{agent, transport, claim_type}`
  - `voiceplane_gateway_sessions_completed_total{agent, status}`
  - `voiceplane_gateway_sessions_active{agent}`
  - `voiceplane_gateway_rejected_429_total{agent}`
  - `voiceplane_gateway_pod_claim_seconds`
- **Built-In `PrometheusRule` Alerts:** `VoiceplanePoolSaturated429`, `VoiceplaneWarmPoolDepleted`, `VoiceplaneHighSessionErrorRate`, and `VoiceplaneSlowColdStart` (p95 cold-start pod claim over 10 s: calls are waiting on pod creation).
- **Pod churn:** with the default `reusePolicy: Never`, every call deletes its agent pod and creates a new one. Scheduler, CNI, kubelet, quota admission and registry latency then cap the call rate. For trusted single-tenant agents, use `spec.scaling.reusePolicy: Cooldown`, which returns the pod to the warm pool. Keep `minAgents` above the expected burst, and watch `VoiceplaneSlowColdStart`.
- **Registry on the pod-start path:** `agents.forceImagePullAlways` (default true) makes every agent pod start check the registry, so a registry outage stops warm-pool refills. Put a pull-through mirror in the cluster or region (`platform.mirrorRegistry`). Only on trusted single-tenant clusters, pin agent images by digest and set it false (`IfNotPresent`); a cached image then runs without a pull-credential re-check.
- **Tenant quotas:** `tenantDefaults.resourceQuota` applies per tenant namespace and is shared by all its agents. Size `pods`, `requests.cpu` and `requests.memory` together for the sum of the agents' `maxAgents` plus their warm pools. With the default `agent-1x` profile (`500m` CPU / `1Gi` RAM request), `32` CPUs / `64Gi` fit **64** default agent pods whatever `pods` says (the `LimitRange` `250m` / `512Mi` defaultRequest only fills in containers that omit explicit requests). An agent that reaches the quota shows `Degraded`.
- **Custom runner ports & legacy Ingress:** If any `VoiceAgent` sets `spec.runnerPort` to a port other than `8080`, add it to `networkPolicy.extraRunnerPorts` so the tenant isolation policy permits Gateway ingress to that port. On clusters without Gateway API CRDs, enable `gateway.ingress.enabled: true` (routes `/v1`, `/auth`, `/scim`, `/ws`, `/healthz`, and `/` to Dashboard; never `/internal` or `/metrics`).
- **Extensible AI provider catalog:** Add custom or on-prem AI provider presets at runtime without rebuilding the Gateway via Helm `gateway.extraProviders` or env vars `VOICEPLANE_EXTRA_PROVIDERS_JSON` / `VOICEPLANE_EXTRA_PROVIDERS_FILE`.
- **Credential rotation:** Valkey and livekit-server read their credentials only at start-up, so the chart puts a digest of them on their pods and `helm upgrade` restarts them when one changes (a short Redis outage for the standalone Valkey). The first upgrade to this chart version restarts both once. See the [chart README](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#rotating-credentials).
- **Grafana Dashboard:** Automatically provisioned as a ConfigMap (`grafana_dashboard: "1"`) when `observability.grafanaDashboard.enabled: true`.
- **OpenTelemetry:** Set `observability.defaultOtlpEndpoint` to inject `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME=voiceplane-<agent>` into agent pods.

### Data Retention, Session Reaper & Operator Tuning

Configure via `gateway.extraEnv` / `operator.extraEnv` as needed (setting a retention period or reaper interval to `0` disables that sweep):

| Component | Environment Variable | Default | Purpose |
|---|---|---|---|
| Gateway | `VOICEPLANE_SESSION_EVENT_RETENTION_DAYS` | `30` | Purges call timeline events **and** stored WAV recordings older than N days. |
| Gateway | `VOICEPLANE_WEBHOOK_DELIVERY_RETENTION_DAYS` | `30` | Purges historical webhook delivery rows. |
| Gateway | `VOICEPLANE_SESSION_RETENTION_DAYS` | `90` | Purges completed session metadata records. |
| Gateway | `VOICEPLANE_AUDIT_LOG_RETENTION_DAYS` | `365` | Purges audit trail rows older than N days (`0` = keep forever). |
| Gateway | `VOICEPLANE_AGENT_REVISION_RETENTION_COUNT` | `50` | Keeps the latest N deployment revisions per agent. |
| Gateway | `VOICEPLANE_RETENTION_DELETE_BATCH_SIZE` | `10000` | Rows deleted per batch commit during retention cleanup. |
| Gateway | `VOICEPLANE_SESSION_REAPER_INTERVAL_SECONDS` | `60` | Interval for reaping orphaned/crashed `active` sessions. |
| Gateway | `VOICEPLANE_SESSION_REAPER_GRACE_SECONDS` | `90` | Grace window before marking an orphaned session timed out. |
| Gateway | `VOICEPLANE_WEBHOOK_MAX_ATTEMPTS` | `5` | Maximum durable delivery attempts (`2s, 10s, 30s, 120s` backoff). |
| Gateway | `VOICEPLANE_MAX_COLD_START_WAITERS` | `500` | Cap on concurrent cold-start waiters (excess returns `503` + `Retry-After: 5`). |
| Gateway | `VOICEPLANE_ENABLE_DOCS` | unset | Overrides OpenAPI `/docs` & `/openapi.json` (`true` / `false`; default off in `auth.mode=enforced`). |
| Operator | `VOICEPLANE_RECONCILE_WORKERS` | `16` | Concurrent agent reconciliation workers. |
| Operator | `VOICEPLANE_RECONCILE_INTERVAL_SECONDS` | `60` | Periodic reconciliation resync interval. |
| Operator | `VOICEPLANE_MAX_POD_CREATES_PER_PASS` | `50` | Max new agent pods created per reconcile pass. |
| Operator | `VOICEPLANE_POD_CREATE_CONCURRENCY` | `10` | Parallel Kubernetes pod-create API calls. |
| Operator | `VOICEPLANE_CRASH_BACKOFF_BASE_SECONDS` / `MAX_SECONDS` | `10` / `300` | Exponential backoff when an agent revision crash-loops. |
| Operator | `VOICEPLANE_REQUIRE_NETWORK_POLICY` | `true` | Refuse creating agent pods in a namespace missing `voiceplane-agents-isolation`. |

---

## Local Cloud E2E Verification (GKE & EKS)

To run a full 3-node enterprise E2E suite (with `productionGuard: true`, digest-pinned registry images, keyless GCS Workload Identity or S3 IRSA recordings for both Gateway and LiveKit Egress, Dataplane V2 / VPC CNI isolation, cross-node `hostNetwork` SIP, Playwright UI against the external LoadBalancer, and `helm upgrade` / `rollback`) on demand from your local machine:

```bash
# GKE (requires: gcloud, gke-gcloud-auth-plugin, kubectl, helm, docker)
make gke-e2e

# AWS EKS (requires: aws, eksctl, kubectl, helm, docker)
make eks-e2e
```

Both scripts push images before creating the cluster and tear down all cloud resources automatically on exit (pass `KEEP_CLUSTER=1` to keep the cluster for debugging, then run `make gke-e2e-down` or `make eks-e2e-down`; set `SKIP_BUILD=1`, `SKIP_UI_E2E=1`, or `SKIP_UPGRADE_ROLLBACK_E2E=1` for faster reruns, and `HELM_TIMEOUT`/`ROLLOUT_TIMEOUT` or `PLAYWRIGHT_LOCAL=1` for `kind-e2e-enterprise` / `kind-e2e-ui`).
