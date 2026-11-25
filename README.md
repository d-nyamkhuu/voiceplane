# Voiceplane

An open-source, 100% self-hosted Kubernetes control plane for deploying, scaling, and operating real-time [Pipecat](https://github.com/pipecat-ai/pipecat) voice and multimodal AI agents—bringing enterprise control-plane capabilities into your own cluster with **LiveKit** as a first-class transport alongside Daily, WebSockets, Telephony (Twilio/Telnyx/Plivo/Exotel), SIP Trunking, and SmallWebRTC.

## Core Capabilities

- **Pre-Warmed Pod Pools (`minAgents`) & Model Pre-Warming (`prewarm()`):** Keeps idle pods booted with `pipecat-ai` + Silero VAD/turn models pre-loaded in RAM for sub-200ms session claims, with automatic warm-buffer replenishment and scale-to-zero (`minAgents = 0`).
- **Pod-per-Session Isolation & Zero-Downtime Rolling Draining:** Custom Python Kubernetes Operator (`kopf` + `kubernetes-asyncio`) manages Pods via an explicit FSM (`pending → warm → active → draining → terminated`). Rolling deploys recycle warm pods immediately while letting active calls finish cleanly without mid-call disconnects.
- **Pipecat Client Data-Plane API + LiveKit Extension:** Drop-in `POST /v1/public/{agent}/start`, per-session HTTP proxy `/v1/public/{agent}/sessions/{id}/{path}`, generic WebSockets `/ws/session/{id}`, telephony Media Streams (`/ws/twilio`, `/ws/telnyx`, `/ws/plivo`, `/ws/exotel`), SmallWebRTC SDP routing, and native LiveKit room/JWT provisioning (`createLiveKitRoom: true`).
- **Cluster-Local Secrets & Guided AI Providers:** Configure LLM, STT, TTS, and Transport credentials via guided presets or raw Kubernetes `Secret` sets in `voiceplane-agents` (secrets never leave your VPC).
- **Full-Stack Tooling:** Python Runner shim (`voiceplane-runner` with required `pipecat-ai[livekit,silero,websocket,tracing]`), native Typer CLI (`voiceplane` with `voiceplane.toml`, persistent `0600` context config, `--output json|plain|rich`, auth, projects, rollbacks, secrets, and session inspection), React + Vite Control Plane Dashboard with an in-browser **LiveKit & WebSocket Voice Playground**, Helm chart, Prometheus metrics, Grafana dashboard, and OpenTelemetry tracing wiring.

## Enterprise Features (Tiers 1–3)

### Tier 1 — Security, Compliance & High Availability
- **OAuth2 / OIDC SSO + Local Auth + RBAC:** Generic OIDC/OAuth2 (Google, GitHub, Keycloak, Okta, Auth0, Dex) with `admin` / `operator` / `viewer` roles and scoped API Keys CRUD (`public` / `private`).
- **Immutable Audit Logs & SIEM Export:** Append-only audit trail for auth, API keys, secrets, agents, and recordings with structured JSON stdout logging and `/v1/audit-logs/export?format=csv|json` (plus Dashboard viewer).
- **Internal Gateway↔Runner HMAC-SHA256 Signing:** Replay-protected (60s window) `X-Voiceplane-Timestamp` + `X-Voiceplane-Signature` headers authenticating `/claim`, `/stop`, and `/internal/sessions/{id}/complete`.
- **Redis Sliding-Window Rate Limiting:** Per-IP/key rate limits on `/v1/auth/login` and `/v1/public/{agent}/start` returning HTTP `429` with `Retry-After`.
- **PostgreSQL + Alembic Migrations:** Production `postgresql+asyncpg://` support with versioned Alembic migrations (`packages/gateway/voiceplane_gateway/migrations/`).
- **Operator HA Leader Election & Call Eviction Protection:** Kubernetes `coordination.k8s.io/v1` `Lease` leader election (`operator.leaderElection: true`), `PodDisruptionBudget`, and `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` on active/draining call pods.
- **Helm `existingSecret` Hardening:** Supports External Secrets Operator / Vault via `gateway.existingSecret` with zero plaintext secrets in Deployment manifests.

### Tier 2 — Multi-Tenancy, Webhooks & SRE Observability
- **Multi-Tenant Projects & Namespace-Scoped RBAC:** Create isolated Kubernetes namespaces via `/v1/projects`, restrict users and API keys with `allowedNamespaces`, and automatically map IdP groups to roles/namespaces via `VOICEPLANE_OAUTH2_GROUPS_CLAIM`, `VOICEPLANE_OAUTH2_GROUP_ROLE_MAP_JSON`, and `VOICEPLANE_OAUTH2_GROUP_NAMESPACE_MAP_JSON`.
- **Signed Event Webhooks:** HMAC-SHA256 signed (`X-Voiceplane-Webhook-Signature`) webhook delivery with delivery logs and test pings for `session.started`, `session.completed`, `session.error`, `pool.saturated_429`, and `agent.deployed`.
- **Session Latency & Usage Analytics:** `/v1/sessions/analytics` aggregates p50/p95/avg claim latency, call durations, error rates, and LLM/STT/TTS token usage rollups.
- **Prometheus Alerting Rules:** Optional `PrometheusRule` (`observability.prometheusRule.enabled: true`) alerting on `VoiceplanePoolSaturated429`, `VoiceplaneWarmPoolDepleted`, and `VoiceplaneHighSessionErrorRate`.

### Tier 3 — Air-Gapped VPC, SIP Trunking & Call Recording
- **Air-Gapped Image Registry Mirroring:** Set `global.mirrorRegistry` and `global.imagePullSecrets` in Helm `values.yaml` to transparently rewrite all control-plane, Redis, LiveKit, Coturn, SIP, Egress, and Operator-spawned agent pod images to an internal corporate registry. First-party images default to `global.imageRegistry: ghcr.io/d-nyamkhuu` at the chart `appVersion`; `productionGuard` refuses registry-less names and `dev`/`latest` tags without a digest (local kind installs opt out with `global.allowLocalDevImages`).
- **LiveKit SIP Trunking (`livekitSip.enabled: true`):** Optional `livekit/sip` bridge wired to LiveKit + Redis for PSTN/SIP trunking (Twilio, Telnyx, Asterisk, FreeSWITCH) on port 5060 + RTP media range.
- **Opt-In LiveKit Egress Recording (`livekitEgress.enabled: true`):** Disabled by default (HIPAA-safe); when enabled with an S3/GCS bucket (`existingSecret`), operators can start/stop audited call recordings via `POST /v1/sessions/{id}/recording/start` and `/stop`.

## Quickstart (Local `kind` Cluster)

```bash
# 1. Create kind cluster, build images, and install Helm chart (Operator, Gateway+UI, Redis, LiveKit)
make kind-up

# 2. Run end-to-end verification (warm pool, LiveKit /start, session proxy, zero-downtime drain)
make kind-e2e

# 3. Open the Control Plane Dashboard & Live Voice Playground
open http://localhost:8000
```

## Development & Tests

```bash
make install
make test
make lint
make dashboard-build
make helm-lint
```
