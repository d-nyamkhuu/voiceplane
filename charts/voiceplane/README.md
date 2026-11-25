# Voiceplane Helm Chart

Self-hosted Kubernetes control plane and media infrastructure chart for **Voiceplane** (`charts/voiceplane`).

## Prerequisites

- Kubernetes **>= 1.30** (required for `admissionregistration.k8s.io/v1` `ValidatingAdmissionPolicy`)
- Helm **>= 3.14**
- Optional: Gateway API CRDs (`gateway.networking.k8s.io/v1`) if using `gateway.httpRoute.enabled: true`
- Optional: Prometheus Operator CRDs (`monitoring.coreos.com/v1`) if using `observability.serviceMonitor` / `prometheusRule`

## Quick Install (Cluster with Access)

When installing directly with `helm upgrade --install`, the chart automatically generates strong random credentials (kept stable across upgrades via Kubernetes `Secret` lookup) and discovers the Kubernetes API server `EndpointSlice` for egress NetworkPolicies:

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

## Key Value Sections

| Section | Purpose |
|---|---|
| `global.*` | `agentsNamespace`, `productionGuard`, `clientSideRender`, `imageRegistry`, `mirrorRegistry` (air-gap), `imagePullSecrets`. |
| `tenantDefaults.*` | Default `ResourceQuota` (CPU/RAM/ephemeral-storage/GPU/CRD count) and `LimitRange` applied to every tenant namespace. |
| `agents.*` | Allowlists for `allowedServiceAccounts`, `allowedTolerationKeys`, `allowedNodeSelectorKeys`, and `forceImagePullAlways`. |
| `operator.*` | Replicas, `leaderElection` (`Lease` HA), image, metrics port, resources. |
| `gateway.*` | Replicas, `existingSecret`, `databaseUrl` / `databaseFromSecret` (PostgreSQL required for `replicas > 1`), `auth` (local, OAuth2/OIDC, SAML 2.0, SCIM 2.0), `httpRoute`, `ingress`, `turn`, `sipDefault*`, `moq*`. |
| `dashboard.*` | React + Vite Nginx SPA replicas, service, `cspConnectSrc`. |
| `redis.*` | Bundled Valkey (`valkey/valkey:9.2-alpine`, password-protected) or `externalUrl`. |
| `livekit.*`, `coturn.*`, `livekitSip.*`, `livekitEgress.*` | Real-time media server, TURN REST API relay, PSTN/SIP bridge, and opt-in S3/GCS call recording. |
| `observability.*` | `defaultOtlpEndpoint`, `serviceMonitor`, `prometheusRule`, `grafanaDashboard`. |
| `networkPolicy.*` | Default-deny tenant isolation, DNS egress, `apiServerCidrs`, `allowedEgressCidrs`. |

For full production configuration examples, see [docs/deployment.md](../../docs/deployment.md) and [values.yaml](values.yaml).
