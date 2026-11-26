# Production Deployment Guide

Voiceplane ships as a hardened Helm chart in [`charts/voiceplane`](../charts/voiceplane/) targeting Kubernetes **>= 1.30**. By default, `global.productionGuard: true` validates security posture at render time and refuses misconfigured installs.

---

## Prerequisites

- **Kubernetes >= 1.30** with `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy` enabled.
- **CNI supporting `NetworkPolicy`** (Cilium, Calico, Antrea, etc.) to enforce tenant pod egress isolation.
- **External PostgreSQL** (`postgresql+asyncpg://...`) if running more than 1 Gateway replica (the chart rejects `gateway.replicas > 1` with SQLite on a `ReadWriteOnce` PVC).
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
- Explicit infrastructure credentials (store encrypted via SOPS / Sealed Secrets): `gateway.proxySharedSecret`, `livekit.apiKey`, `livekit.apiSecret`, `redis.password` (if bundled Redis is enabled), and `coturn.sharedSecret` (if `coturn.enabled: true`).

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
   - `backend: s3` writes to any S3-compatible store and is required with an external database or `gateway.replicas > 1`; otherwise `/data` is an `emptyDir` wiped on restart, or each replica serves only its own recordings. `productionGuard` refuses those combinations unless you set `gateway.recordingStorage.allowEphemeral: true` (only if you never record calls). For a private endpoint (MinIO, RustFS, Ceph), add its host to `gateway.allowedInternalHosts`.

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
