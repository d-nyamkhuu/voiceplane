# Production install

This page installs Voiceplane for real traffic: credentials in a Secret you manage, PostgreSQL,
TLS through the Kubernetes Gateway API, and `productionGuard` on. Check the
[prerequisites](index.md#prerequisites) first.

## Install with `values-prod.yaml`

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

### 3. Install

!!! warning "Apply the CRD first"

    Helm installs the CRDs in `crds/` on the first install only and never updates them on `helm upgrade`. Apply the `VoiceAgent` CRD yourself before every install or upgrade:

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

## Verify the install

1. Wait for the pods in the release namespace to be ready:

    ```bash
    kubectl get pods -n voiceplane-system
    ```

2. Run the chart's tests:

    ```bash
    helm test voiceplane -n voiceplane-system
    ```

3. Open `gateway.publicUrl` and sign in. The install notes (`helm status voiceplane -n
   voiceplane-system`) print the admin email and how to read the generated password.

4. Deploy an agent with the [CLI](../cli.md) or the dashboard, and place a test call from the
   Voice Playground.

## Next steps

- Choose a [networking mode](networking.md) for WebRTC and SIP media.
- Move Redis, PostgreSQL or recordings to [external services](external-services.md).
- Set up [monitoring and alerts](observability.md).
- Read [Upgrade](upgrade.md) before the next release.

## Test on GKE or EKS

To run a full 3-node enterprise E2E suite (with `productionGuard: true`, digest-pinned registry images, keyless GCS Workload Identity or S3 IRSA recordings for both Gateway and LiveKit Egress, Dataplane V2 / VPC CNI isolation, cross-node `hostNetwork` SIP, Playwright UI against the external LoadBalancer, and `helm upgrade` / `rollback`) on demand from your local machine:

```bash
# GKE (requires: gcloud, gke-gcloud-auth-plugin, kubectl, helm, docker)
make gke-e2e

# AWS EKS (requires: aws, eksctl, kubectl, helm, docker)
make eks-e2e
```

Both scripts push images before creating the cluster and tear down all cloud resources automatically on exit (pass `KEEP_CLUSTER=1` to keep the cluster for debugging, then run `make gke-e2e-down` or `make eks-e2e-down`; set `SKIP_BUILD=1`, `SKIP_UI_E2E=1`, or `SKIP_UPGRADE_ROLLBACK_E2E=1` for faster reruns, and `HELM_TIMEOUT`/`ROLLOUT_TIMEOUT` or `PLAYWRIGHT_LOCAL=1` for `kind-e2e-enterprise` / `kind-e2e-ui`).
