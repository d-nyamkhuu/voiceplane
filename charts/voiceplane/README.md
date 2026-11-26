# Voiceplane Helm Chart

Self-hosted Kubernetes control plane and media infrastructure chart for **Voiceplane** (`charts/voiceplane`).

## Prerequisites

- Kubernetes **>= 1.30** (required for `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy`)
- Helm **>= 3.14**
- Optional: Gateway API CRDs (`gateway.networking.k8s.io/v1`) if using `gateway.httpRoute.enabled: true`
- Optional: Prometheus Operator CRDs (`monitoring.coreos.com/v1`) if using `observability.serviceMonitor` / `prometheusRule`

## Quick Install (Cluster with Access)

When installing directly with `helm upgrade --install`, the chart automatically generates strong random credentials (kept stable across upgrades via Kubernetes `Secret` lookup) and discovers both the Kubernetes API server `EndpointSlice` IPs and `default/kubernetes` Service VIP for egress NetworkPolicies:

```bash
helm upgrade --install voiceplane charts/voiceplane \
  --namespace voiceplane-system \
  --create-namespace \
  --set gateway.publicUrl="https://voiceplane.example.com" \
  --set livekit.clientUrl="wss://livekit.example.com"
```

Read the generated bootstrap admin password (`admin@voiceplane.local`):

```bash
kubectl -n voiceplane-system get secret voiceplane-secrets \
  -o jsonpath='{.data.adminPassword}' | base64 -d; echo
```

## Upgrading CRDs

By design, Helm installs `charts/voiceplane/crds/` on initial `helm install` only and never modifies or deletes CRDs during `helm upgrade`. Always apply the CRD manifest before upgrading the chart:

```bash
kubectl apply -f charts/voiceplane/crds/voiceagent-crd.yaml
helm upgrade voiceplane charts/voiceplane --namespace voiceplane-system -f values-prod.yaml
```

## Cloud WebRTC & SIP Media Networking Modes

WebRTC and SIP require reachable UDP/TCP media paths. Choose the mode that matches your cluster and cloud provider:

### Mode A — Single-Port UDP Mux (Default, Cloud LoadBalancer / NodePort Friendly)

By default, LiveKit multiplexes all WebRTC ICE/UDP sessions onto a single UDP port (`livekit.service.rtcUdpPort: 7882`) alongside WebRTC/TCP fallback (`7881`) and WebSocket signaling (`7880`), coordinating multi-replica state via Redis:

```yaml
livekit:
  enabled: true
  replicas: 2
  clientUrl: "wss://livekit.example.com"
  useExternalIp: true
  service:
    type: LoadBalancer # Exposes 7880/TCP, 7881/TCP, and 7882/UDP on a single cloud NLB
    rtcUdpPort: 7882
```

### Mode B — `hostNetwork: true` (High-Throughput Media, SIP RTP & Coturn Relay Ranges)

Cloud load balancers cannot forward tens of thousands of arbitrary UDP ports (`10000-10100` for SIP RTP or `49152-65535` for Coturn relays). Schedule media components onto a dedicated public-IP node pool with `hostNetwork: true` (`dnsPolicy: ClusterFirstWithHostNet` is set automatically):

```yaml
livekit:
  hostNetwork: true
  useExternalIp: true
  nodeSelector:
    voiceplane.io/node-pool: media
  tolerations:
    - key: voiceplane.io/media
      operator: Equal
      value: "true"
      effect: NoSchedule

livekitSip:
  enabled: true
  hostNetwork: true
  useExternalIp: true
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

### Mode C — `livekit.enabled: false` (External LiveKit Cloud or Non-LiveKit Transports)

Disable the bundled LiveKit server either to connect to an external LiveKit cluster / LiveKit Cloud or to run pure SmallWebRTC, Daily, WebSocket, or direct SIP deployments:

```yaml
# Option C1: External LiveKit Cloud (no in-cluster LiveKit Deployment)
livekit:
  enabled: false
  clientUrl: "wss://my-project.livekit.cloud"
  apiKey: "APIxxxxxxxxxxxx"
  apiSecret: "<32+ char LiveKit secret>"

# Option C2: Pure SmallWebRTC / Daily / WebSocket (no LiveKit keys required, even in clientSideRender)
livekit:
  enabled: false
```

## Private Registry Pull Secrets

`global.imagePullSecrets` takes a list of **Secret name strings** (not `{name: ...}` maps) and propagates them to both control-plane pods and operator-managed agent pods:

```yaml
global:
  imageRegistry: registry.internal.corp/voiceplane
  imagePullSecrets:
    - corp-registry-creds
```

Or via `--set`:

```bash
--set "global.imagePullSecrets[0]=corp-registry-creds"
```

## GitOps / Client-Side Rendering (`helm template`, Argo CD, Flux)

`helm template` and client-side GitOps renderers cannot call `lookup`. With `global.productionGuard: true`, explicitly declare `global.clientSideRender=true` and provide stable secrets and API server CIDRs:

```bash
helm template voiceplane charts/voiceplane \
  --namespace voiceplane-system \
  --set global.clientSideRender=true \
  --set gateway.existingSecret=voiceplane-app-secrets \
  --set "networkPolicy.apiServerCidrs[0]=<APISERVER_IP>/32" \
  --set gateway.proxySharedSecret="<32+ char secret>" \
  --set livekit.apiKey="API<key>" \
  --set livekit.apiSecret="<32+ char secret>" \
  --set redis.password="<32+ char secret>"
```

*(When `livekit.enabled=false` without external LiveKit, `livekit.apiKey` and `livekit.apiSecret` are not required.)*

## Key Value Sections

| Section | Purpose |
|---|---|
| `global.*` | `agentsNamespace`, `productionGuard`, `clientSideRender`, `imageRegistry`, `mirrorRegistry` (air-gap), `imagePullSecrets` (list of Secret name strings). |
| `tenantDefaults.*` | Default `ResourceQuota` (CPU/RAM/ephemeral-storage/GPU/CRD count) and `LimitRange` applied to every tenant namespace. |
| `agents.*` | Allowlists for `allowedServiceAccounts`, `allowedTolerationKeys`, `allowedNodeSelectorKeys`, and `forceImagePullAlways`. |
| `operator.*` | Replicas (`> 1` requires `leaderElection: true`), `leaderElection` (`Lease` HA), image, metrics port, resources. |
| `gateway.*` | Replicas, `terminationGracePeriodSeconds`, `existingSecret` (application keys and `proxySharedSecret`), `databaseUrl` / `databaseFromSecret` (PostgreSQL required for `replicas > 1`), `recordingStorage` (filesystem; S3 with static keys or the AWS credential chain; GCS with Workload Identity or a key file), `serviceAccount.annotations` (IRSA), `extraEnv` / `extraVolumes` / `extraVolumeMounts` (e.g. a database CA), `auth` (local, OAuth2/OIDC, SAML 2.0, SCIM 2.0), `httpRoute`, `ingress`, `turn`, `sipDefault*`, `moq*`. |
| `dashboard.*` | React + Vite unprivileged Nginx SPA (`readOnlyRootFilesystem`), replicas, service, `cspConnectSrc`. |
| `redis.*` | Bundled Valkey (`valkey/valkey:9.2-alpine`, password-protected, always on a PVC with AOF: `persistence.existingClaim`, or `persistence.size` / `storageClass` / `accessModes` for the chart-created claim), or `externalUrl` (credential-free `redis://` / `rediss://`, plus `username` and `password`), which deploys no bundled Valkey. The password can come from `existingSecret` / `existingSecretPasswordKey`. |
| `livekit.*`, `coturn.*`, `livekitSip.*`, `livekitEgress.*` | Single-port UDP mux (`7882`) or `hostNetwork` media server, TURN/TURNS REST API relay, PSTN/SIP bridge, and opt-in S3/GCS call recording (`serviceAccountName` for IRSA / Workload Identity). `livekit.existingSecret` and `coturn.existingSecret` take the API key/secret and TURN secret from your own Secrets. |
| `observability.*` | `defaultOtlpEndpoint`, `serviceMonitor`, `prometheusRule`, `grafanaDashboard`. |
| `networkPolicy.*` | Default-deny tenant isolation, DNS egress (`dns.nodeLocalCidrs` for NodeLocal DNSCache), `apiServerCidrs`, `allowedEgressCidrs`. |
| `pdb.*` | Protects both `active` and `draining` voice call pods (`maxUnavailable: 0`) and HA Gateway pods. |

For full production configuration examples, see [docs/deployment.md](../../docs/deployment.md) and [values.yaml](values.yaml).
