# Production Deployment Guide

Voiceplane ships as a hardened Helm chart in [`charts/voiceplane`](../charts/voiceplane/) targeting Kubernetes **>= 1.30**. By default, `global.productionGuard: true` validates security posture at render time and refuses misconfigured installs.

---

## Prerequisites

- **Kubernetes >= 1.30** with `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy` enabled.
- **CNI supporting `NetworkPolicy`** (Cilium, Calico, Antrea, etc.) to enforce tenant pod egress isolation.
- **External PostgreSQL** (`postgresql+asyncpg://...`) if running more than 1 Gateway replica (the chart rejects `gateway.replicas > 1` with SQLite on a `ReadWriteOnce` PVC).
- **A default StorageClass** (or `redis.persistence.storageClass` / `existingClaim`): the bundled Valkey always runs on a PersistentVolumeClaim with AOF, because it holds logout and account-disable revocations, SAML replay caches and live-call routing. Use `redis.persistence.existingClaim` for a PVC you created, or `size` / `storageClass` / `accessModes` for the one the chart creates (`<release>-redis-data`, kept on uninstall). There is no emptyDir mode; for multi-node HA set `redis.externalUrl` to a managed Valkey/Redis with persistence.
- **TLS termination** via Kubernetes Gateway API (`HTTPRoute`, recommended) or `Ingress`.

---

## Understanding `productionGuard`

With `global.productionGuard: true` (the default), Helm fails the render if any of these checks fail:

1. **Weak or published credentials:** Any secret matching known dev defaults or shorter than the minimum length (32 chars for cryptographic secrets/keys, 12 chars for admin password).
2. **Insecure switches:** `gateway.auth.mode=optional`, `global.allowInsecureDefaults=true`, `rbac.admissionPolicy.enabled=false`, or setting `global.agentsNamespace` to a reserved namespace (`kube-system`, `default`, release namespace).
3. **Unqualified or mutable first-party images:** Gateway, Operator, Dashboard, and default Runner images must include a registry host and must not use `dev`/`latest` tags without a `sha256:` digest (kind overrides this with `global.allowLocalDevImages: true`).
4. **Open SSO self-registration with elevated role:** Enabling OAuth2/SAML with `allowOpenRegistration: true` and `defaultRole != viewer`.
5. **Non-deterministic client-side renders:** Rendering without cluster access (`helm template`, Argo CD, Flux) without `global.clientSideRender=true` plus explicit `gateway.existingSecret`, `networkPolicy.apiServerCidrs`, and infrastructure secrets.

---

## Standard Production Install (`values-prod.yaml`)

### 1. Create the Application Secret (`gateway.existingSecret`)

Use External Secrets Operator, Sealed Secrets, or Vault to create `voiceplane-app-secrets` in `voiceplane-system` with these keys:

| Key | Required | Notes |
|---|---|---|
| `jwtSecret` | Yes | >= 32 random chars (user session JWT signing). |
| `sessionTokenSecret` | Yes | >= 32 random chars (one-time WS/session tokens). |
| `internalAuthSecret` | Yes | >= 32 random chars (cluster KDF master for Gateway ↔ Runner). |
| `adminPassword` | If `localEnabled: true` | >= 12 chars (bootstrap admin password). |
| `databaseUrl` | If `databaseFromSecret: true` | `postgresql+asyncpg://user:pass@host:5432/voiceplane` |
| `telephonyAuthSecret` | Optional | >= 32 chars (shared secret for telephony webhooks/WS). |
| `oauth2ClientSecret` | Optional | >= 16 chars (OIDC client secret). |
| `scimBearerToken` | Optional | >= 32 chars (static SCIM 2.0 bearer token). |
| `dailyApiKey` | Optional | Daily.co REST API key. |

### 2. Configure `values-prod.yaml`

```yaml
global:
  agentsNamespace: voiceplane-agents
  imageRegistry: ghcr.io/your-org

operator:
  replicas: 2
  leaderElection: true

gateway:
  replicas: 2
  publicUrl: "https://voiceplane.example.com"
  existingSecret: voiceplane-app-secrets
  databaseFromSecret: true
  persistence:
    enabled: false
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
  enabled: true
  clientUrl: "wss://livekit.example.com"
  useExternalIp: true
  httpRoute:
    enabled: true
    parentRefs:
      - name: main-gateway
        namespace: gateway-system
        sectionName: https
    hostnames:
      - livekit.example.com

observability:
  defaultOtlpEndpoint: "http://otel-collector.monitoring.svc.cluster.local:4317"
  serviceMonitor:
    enabled: true
  prometheusRule:
    enabled: true
  grafanaDashboard:
    enabled: true

networkPolicy:
  # Permit Gateway pods to reach external managed PostgreSQL (RDS) and Valkey/Redis (ElastiCache) CIDRs
  gatewayAllowedEgressCidrs:
    - "10.20.30.0/24"
  # If using external Valkey/Redis (redis.externalUrl), also permit Operator egress:
  operatorAllowedEgressCidrs:
    - "10.20.30.0/24"
  # ...and the bundled media components that use Redis too (release namespace is default-deny):
  livekitAllowedEgressCidrs:
    - "10.20.30.0/24"
  livekitSipAllowedEgressCidrs: # only when livekitSip.enabled
    - "10.20.30.0/24"
  livekitEgressAllowedEgressCidrs: # only when livekitEgress.enabled
    - "10.20.30.0/24"

pdb:
  enabled: true
  gatewayMinAvailable: 1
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

> **Note:** On startup, the Gateway automatically runs Alembic database migrations (`packages/gateway/voiceplane_gateway/migrations/`) against PostgreSQL or SQLite.

> **Upgrading without your values file:** pass `--reset-then-reuse-values`, not `--reuse-values`. `--reuse-values` re-applies the *previous chart's* defaults too, so new settings are missing and removed ones come back (for example `redis.persistence.enabled`, which the chart now refuses: the bundled Redis is always persistent).
>
> **Upgrading to the always-persistent Redis:** the first upgrade from a release whose Redis ran on an emptyDir moves it onto a new, empty PVC, so its in-memory state (logout revocations, SAML replay caches, routing of calls in progress) starts empty once; schedule it outside call hours.

---

## Cloud WebRTC Networking Modes (A / B / C)

WebRTC media requires direct UDP reachability without symmetric kube-proxy port translation breaking ICE candidates. Choose one of three supported topologies depending on scale:

### Mode A: Single-Port UDP Mux + `LoadBalancer` *(Default — Recommended for EKS / GKE / AKS)*
By default, bundled LiveKit multiplexes all WebRTC ICE/RTP traffic onto a single UDP port (`7882/UDP`) plus TCP fallback (`7881/TCP`) exposed through a Kubernetes `LoadBalancer` Service:

```yaml
livekit:
  enabled: true
  clientUrl: "wss://livekit.example.com"
  useExternalIp: true
  service:
    type: LoadBalancer # Exposes 7880/TCP, 7881/TCP, and 7882/UDP single-port mux
    rtcUdpPort: 7882
    rtcTcpPort: 7881
```

This avoids opening wide ephemeral NodePort ranges on cloud load balancers while supporting hundreds of concurrent calls per SFU pod.

### Mode B: `hostNetwork: true` on Dedicated Media Nodes *(SIP / Coturn / Multi-Node LiveKit)*
When running **LiveKit SIP** (which requires a contiguous RTP UDP range such as `10000-20000/UDP`), **Coturn** TURN relays, or multi-node high-throughput **LiveKit** SFU pools, schedule media pods onto nodes with public Elastic/Static IPs using `hostNetwork: true` (`dnsPolicy: ClusterFirstWithHostNet` is set automatically):

```yaml
livekit:
  enabled: true
  hostNetwork: true
  useExternalIp: true

livekitSip:
  enabled: true
  hostNetwork: true

coturn:
  enabled: true
  hostNetwork: true
```

### Mode C: External LiveKit SFU or Non-LiveKit Transports (`livekit.enabled: false`)
If you use LiveKit Cloud, an existing dedicated SFU cluster, or run exclusively over SmallWebRTC/WHIP, WebSockets, Telephony Media Streams, or Daily, disable the bundled SFU and supply external credentials:

```yaml
# Option C1: External LiveKit Cloud / dedicated SFU (no in-cluster LiveKit Deployment)
livekit:
  enabled: false
  clientUrl: "wss://your-project.livekit.cloud"
  apiKey: "APIxxxxxxxxxxxx"
  apiSecret: "<32+ char LiveKit secret>"

# Option C2: Pure SmallWebRTC / Daily / WebSocket / Telephony (no LiveKit keys needed)
livekit:
  enabled: false
```

---

## Network Policies

With `networkPolicy.enabled` (default) the release namespace is **default-deny** (`networkPolicy.defaultDeny: true`). Every bundled component has its own allow policy: gateway, operator, redis, dashboard, livekit, livekit-sip, livekit-egress and coturn. Media components accept traffic on their public ports from anywhere. Their egress reaches only the public internet, never private, metadata or reserved ranges, plus the in-cluster peers they need. LiveKit Egress may reach public HTTPS (S3/GCS) on TCP 443 only.

Private destinations must be listed explicitly:

- `networkPolicy.livekitSipAllowedEgressCidrs`: on-prem PBXs or SIP trunks in private ranges.
- `networkPolicy.livekitEgressAllowedEgressCidrs`: in-cluster or private S3-compatible storage (MinIO, RustFS).
- `networkPolicy.livekitAllowedEgressCidrs`: private WebRTC clients.
- `coturn.allowedPeerCidrs`: TURN relay peers, used when `coturn.allowClusterPeers` is true.

Any pod you add to the release namespace yourself needs its own NetworkPolicy, or set `networkPolicy.defaultDeny: false`.

---

## GitOps Rendering (Argo CD / Flux / `helm template`)

Because offline template rendering has no Kubernetes API access (`lookup` returns empty), set `global.clientSideRender: true` and supply:
- `networkPolicy.apiServerCidrs` — discover via `kubectl get endpointslice -n default kubernetes -o jsonpath='{.items[*].endpoints[*].addresses[*]}'`
- `gateway.existingSecret`
- `proxySharedSecret` as a key of `gateway.existingSecret`, and each other infrastructure credential either from its component's Secret (`redis.existingSecret`, `livekit.existingSecret`, `coturn.existingSecret`; see [Pre-Created Credential Secrets](#pre-created-credential-secrets)) or as an explicit value stored encrypted via SOPS / Sealed Secrets: `livekit.apiKey` + `livekit.apiSecret`, `redis.password` (if bundled Redis is enabled), and `coturn.sharedSecret` (if `coturn.enabled: true`).

---

## External Services (Redis, PostgreSQL, S3, LiveKit)

Every stateful dependency can live outside the chart. Credentials are only ever read from Kubernetes Secrets; nothing secret is rendered into a Deployment, ConfigMap or argv.

### Redis / Valkey (`redis.externalUrl`)

```yaml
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

- Setting `externalUrl` deploys no bundled Valkey (no Deployment, PVC, Service or NetworkPolicy), whatever `redis.enabled` says. `redis.enabled: false` without `externalUrl` fails the render.
- The URL must not contain credentials: it is plain env in the gateway and operator Deployments, so the render fails on `user:pass@`. The gateway and operator get the password as a separate Secret-backed variable, so it needs no URL escaping.
- LiveKit, SIP and Egress use the same server: `rediss://` turns on TLS (certificate verified), and `username` and the password are passed through.
- `rediss://` verifies the server against the public CA bundles in the images; a Redis whose certificate is signed by a private CA is not supported yet.

### PostgreSQL (`gateway.databaseUrl` / `gateway.databaseFromSecret`)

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

### LiveKit (`livekit.enabled: false`)

Point the gateway, SIP and Egress at your own LiveKit with `livekit.internalUrl` (in-cluster or private URL) and `livekit.clientUrl` (what browsers connect to), and give its API key and secret as `livekit.apiKey` / `livekit.apiSecret` or through `livekit.existingSecret`.

### Pre-Created Credential Secrets

Each credential can come from a Secret you create (External Secrets, Vault, SOPS) or one another tool already made, such as your managed Redis tooling or the LiveKit chart. Point the component at it and name the key; the chart then renders no copy of that credential and every consumer reads your Secret:

| Credential | Setting (key setting, default) | Used by | Rules |
|---|---|---|---|
| Dashboard → gateway proxy secret | `gateway.existingSecret` (key `proxySharedSecret`) | gateway, dashboard | 32+ of `A-Z a-z 0-9 . _ ~ + / = -` (nginx sends it in a quoted header) |
| Redis password | `redis.existingSecret` (`existingSecretPasswordKey`, `password`) | bundled Valkey, gateway, operator, LiveKit, SIP, Egress | 32+ (bundled), 16+ (external); with it set an external Redis is always sent a password |
| LiveKit API key and secret | `livekit.existingSecret` (`existingSecretApiKeyKey` `apiKey`, `existingSecretApiSecretKey` `apiSecret`) | bundled or external LiveKit, gateway, SIP, Egress | key: letters, digits, `_`, `-`; secret 32+ |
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

No value may contain a newline. The matching values (`gateway.proxySharedSecret`, `redis.password`, `livekit.apiKey`/`apiSecret`, `coturn.sharedSecret`) must stay empty, and with cluster access `productionGuard` checks each Secret's key at install time. **Upgrading with `gateway.existingSecret`:** that Secret must now also hold `proxySharedSecret` (copy the current value from `<release>-secrets` to keep sessions undisturbed); `productionGuard` names the missing key. Once a component's Secret takes over, the chart deletes its own copy, so moving back to chart-managed credentials generates a new one (set the value explicitly to keep the old one). The chart cannot checksum a Secret it does not render, so pods pick up a rotated value when they next restart; use a reloader (for example stakater/Reloader) to roll them automatically. The bundled Valkey, LiveKit and coturn read these values at start-up (Valkey from stdin, LiveKit from an env config body, coturn into a file on an in-memory volume), never from argv.

---

## Air-Gapped VPC Deployment (`global.mirrorRegistry`)

To run completely offline without pulling from Docker Hub, GHCR, or public registries:

```yaml
global:
  mirrorRegistry: "registry.internal.corp/voiceplane-mirror"
  imagePullSecrets: ["internal-registry-creds"]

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

Setting `global.mirrorRegistry` rewrites **every** chart image (Gateway, Operator, Dashboard, Runner base, Valkey/Redis, LiveKit, Coturn, LiveKit SIP, LiveKit Egress) and passes `VOICEPLANE_DEFAULT_IMAGE_REGISTRY` to the Operator so tenant agent pod images are transparently mirrored too.

---

## Optional Enterprise Add-Ons

### LiveKit SIP Trunking (`livekitSip.enabled: true`)
Deploys `livekit/sip` wired to LiveKit and Redis on port `5060` + RTP range `10000-10100` for inbound/outbound PSTN calls (Twilio, Telnyx, Asterisk, FreeSWITCH). Manage inbound trunks, outbound trunks, dispatch rules, and outbound dialouts via the Dashboard (`SIP & Telephony`) or `/v1/sip/trunks`, `/v1/sip/outbound-trunks`, `/v1/sip/dispatch-rules`, and `/v1/agents/{name}/dialout` (`operator`+ for active namespace, `system_admin` cluster-wide).

### Opt-In Call Recording (`spec.observability.autoRecord` & `livekitEgress.enabled: true`)
Disabled by default (HIPAA-safe). Voiceplane supports two complementary opt-in recording modes:
1. **Transport-Agnostic Runner WAV Capture (`spec.observability.autoRecord: true` or `/start` `recordSession: true`):** Captures stereo/mixed caller + assistant WAV audio across **every** transport (LiveKit, SmallWebRTC, WebSocket, PSTN Telephony, SIP, Daily, MOQ) with in-browser playback and download via `GET /v1/sessions/{session_id}/recording/audio`. The runner uploads the WAV to the Gateway, which stores it in `gateway.recordingStorage` (the database keeps only metadata):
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
2. **Cloud Bucket Archival via LiveKit Egress (`livekitEgress.enabled: true`):** Streams LiveKit room recordings directly to S3 or GCS using a credentials Secret (`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or `GOOGLE_APPLICATION_CREDENTIALS`):

```yaml
livekitEgress:
  enabled: true
  storage:
    type: s3
    bucket: my-voiceplane-recordings
    region: us-east-1
    existingSecret: egress-s3-creds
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
- **Built-In `PrometheusRule` Alerts:** `VoiceplanePoolSaturated429`, `VoiceplaneWarmPoolDepleted`, and `VoiceplaneHighSessionErrorRate`.
- **Grafana Dashboard:** Automatically provisioned as a ConfigMap (`grafana_dashboard: "1"`) when `observability.grafanaDashboard.enabled: true`.
- **OpenTelemetry:** Set `observability.defaultOtlpEndpoint` to inject `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME=voiceplane-<agent>` into agent pods.
