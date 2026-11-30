# Voiceplane

An open-source, 100% self-hosted Kubernetes control plane and data plane for deploying, scaling, and operating real-time [Pipecat](https://github.com/pipecat-ai/pipecat) voice and multimodal AI agents—with **LiveKit** as a first-class transport alongside Daily, WebSockets, Telephony (Twilio/Telnyx/Plivo/Exotel/Vonage/Jambonz/Genesys), SIP Trunking, SmallWebRTC/WHIP, and MOQ.

![Voiceplane System Architecture](docs/assets/architecture.svg)

## Highlights

- **Warm Pod Pools & Model Pre-Warming:** Keep idle pods booted with `pipecat-ai` + Silero VAD/turn models pre-loaded via `prewarm()`, claim atomically with conditional pod-label patches (no external pool state), replenish automatically, or scale to zero (`minAgents: 0`).
- **Pod-per-Session Isolation & Zero-Downtime Rolling Draining:** Custom Kubernetes Operator (`kopf` + `kubernetes-asyncio`) manages `VoiceAgent` (`voiceagents.voiceplane.io/v1alpha1`) pods across an explicit FSM (`pending → warm → active → draining → terminated`). Rolling updates recycle warm pods immediately while letting live calls finish cleanly.
- **Pipecat Client Data-Plane Compatibility:** Drop-in `POST /v1/public/{agent}/start`, per-session HTTP proxy `/v1/public/{agent}/sessions/{id}/{path}`, WebSockets (`/ws/session/{id}`, `/ws/{provider}`), SmallWebRTC/WHIP, and native LiveKit room/JWT provisioning.
- **Outbound Dialing, Call Transfers & Transport-Agnostic Recording:** Trigger outbound PSTN/SIP calls (`POST /v1/agents/{name}/dialout` across LiveKit SIP, Twilio, Telnyx, and baresip), execute live cold/warm call transfers (`/v1/sessions/{id}/transfer`) and DTMF injection, and capture opt-in WAV/Egress call recordings (`spec.observability.autoRecord`) with embedded playback in the Call Session Viewer.
- **Native Control Plane, `voiceplane dev` CLI & Dashboard:** Canonical `/v1/*` API, `voiceplane` CLI (`voiceplane dev` zero-K8s local runner, `voiceplane.toml` with `bot_file`, rollbacks, canary traffic splitting, outbound dial/transfer), and React + Vite Dashboard with a full-duplex **Voice Playground** (including browser 8kHz μ-law PSTN simulation).
- **Enterprise-Ready Security & Governance:** OIDC/OAuth2 + SAML 2.0 SSO, SCIM 2.0 provisioning, RBAC (`viewer` / `operator` / `admin` / `system_admin`), multi-tenant namespace isolation with `ValidatingAdmissionPolicy` + `NetworkPolicy` + `ResourceQuota`, per-pod derived HMAC-SHA256 keys, immutable audit logs, signed webhooks with delivery retry, air-gapped registry mirroring, and SIP trunking.

---

## Dashboard Preview

### Cluster Overview & Warm-Pool Telemetry
![Voiceplane Dashboard Overview](docs/assets/screenshots/overview.png)

<details>
<summary><strong>More screenshots:</strong> Agents &amp; Canary Pools, Call Session Timeline, Voice Playground, and AI Providers</summary>

#### Agents & Pre-Warmed Pod Pools (Canary + Zero-Downtime Draining)
![Voiceplane Agents and Pools](docs/assets/screenshots/agents-pools.png)

#### Sessions & Call Timeline Viewer (Transcripts, Latency & Tool Calls)
![Voiceplane Call Session Viewer](docs/assets/screenshots/sessions-timeline.png)

#### In-Browser Voice Playground (LiveKit, WebRTC, Daily, WebSocket, PSTN, SIP & MOQ)
![Voiceplane Voice Playground](docs/assets/screenshots/voice-playground.png)

#### Guided AI Providers & Cluster-Local Kubernetes Secrets (114 Presets)
![Voiceplane AI Providers and Secrets](docs/assets/screenshots/ai-providers.png)

</details>

---

## Quickstart (Local `kind` Cluster)

### Prerequisites
- Docker, [`kind`](https://kind.sigs.k8s.io/) >= v0.33.0 (older releases may not enforce NetworkPolicy), `kubectl`, `helm` (>= 3.14), Python 3.12+ with [`uv`](https://docs.astral.sh/uv/), and Node.js 22+ (Node 24 in CI; only needed if rebuilding or testing the dashboard).
- Kubernetes >= 1.30 (for `ValidatingAdmissionPolicy`).

### 1. Boot the Local Cluster

```bash
# Install the local Python workspace and CLI (.venv/bin/voiceplane)
make install

# Create kind cluster, build images, and install charts/voiceplane
make kind-up
```

### 2. Sign In & Deploy Your First Agent

```bash
# Read the Helm-generated bootstrap admin password
ADMIN_PASS=$(kubectl -n voiceplane-system get secret voiceplane-secrets \
  -o jsonpath='{.data.adminPassword}' | base64 -d)

# Authenticate the CLI (saves session token to ~/.config/voiceplane/config.toml with 0600 perms)
printf '%s\n' "$ADMIN_PASS" | .venv/bin/voiceplane auth login \
  --email admin@voiceplane.local --password-stdin

# Copy .env.example, add your OPENAI_API_KEY / DEEPGRAM_API_KEY, and store in-cluster
cp .env.example .env
.venv/bin/voiceplane secrets set ai-keys --file .env

# Deploy the reference LiveKit agent from voiceplane.toml
.venv/bin/voiceplane deploy -f examples/livekit-agent/voiceplane.toml --secrets ai-keys

# Inspect pool readiness and open the Dashboard + Voice Playground
.venv/bin/voiceplane agent status example-livekit-agent
open http://localhost:8000
```

> **Fast Local Iteration (No Docker / Kubernetes Required):** Run `.venv/bin/voiceplane dev examples/livekit-agent/bot.py` to test and hot-reload any `bot.py` locally with `voiceplane-runner` before deploying to your cluster.

### 3. Verify the Install (Optional)

These suites test the platform rather than set it up. `make kind-e2e` checks the warm pool, LiveKit `/start`, the session proxy and zero-downtime draining on the cluster from step 1.

`make kind-e2e-enterprise` is much heavier: it **upgrades the same release in place** to a test configuration (two gateway replicas on PostgreSQL, SIP, Egress, test-only secrets, Dex OIDC and Keycloak SAML test IdPs), then runs the Playwright suite that clicks through every dashboard page. It takes a long time and tens of GB of disk, so run it on a throwaway cluster (`make kind-down && make kind-up` afterwards for a clean setup).

```bash
make kind-e2e             # warm pool, LiveKit /start, proxy, zero-downtime drain
make kind-e2e-enterprise  # enterprise suite + Playwright UI suite (reconfigures the release)
make kind-e2e-ui          # rerun only the Playwright UI suite
```

`SKIP_UI_E2E=1` skips the UI suite, and `VOICEPLANE_UI_TOUR=1 make kind-e2e-ui` saves desktop and mobile screenshots of every page to `dashboard/e2e/.screenshots/`. The UI suite needs only Docker (it runs in the Playwright image). In GitHub Actions these suites run only for releases (`v*` tags, via `release.yml`).

### Installing a Released Chart

Tagged releases publish signed images to `ghcr.io/d-nyamkhuu/voiceplane/*` and the chart to `oci://ghcr.io/d-nyamkhuu/charts/voiceplane`, so a real cluster needs no local build:

```bash
helm upgrade --install voiceplane oci://ghcr.io/d-nyamkhuu/charts/voiceplane \
  --version 0.2.0 --namespace voiceplane-system --create-namespace -f values-prod.yaml
```

See [Production install](https://d-nyamkhuu.github.io/voiceplane/deploy/production/) for `values-prod.yaml`.

---

## Documentation

The documentation is published as a searchable site at **[d-nyamkhuu.github.io/voiceplane](https://d-nyamkhuu.github.io/voiceplane/)**.

| Guide | What It Covers |
|---|---|
| **[Architecture](https://d-nyamkhuu.github.io/voiceplane/architecture/)** | System topology, components, Pod FSM, atomic warm-pool claiming, zero-downtime draining, canary rollouts, and per-pod key derivation. |
| **[CLI Reference & `voiceplane.toml`](https://d-nyamkhuu.github.io/voiceplane/cli/)** | Full `voiceplane` CLI command reference (`init`, `dev`, `auth`, `projects`, `deploy`, `agent`, `secrets`, `sessions`, `keys`, `webhooks`, `audit`, `analytics`), `voiceplane.toml` schema, output modes, and CI usage. |
| **[Deploy](https://d-nyamkhuu.github.io/voiceplane/deploy/)** | Quickstart on kind, production install with `productionGuard`, WebRTC networking modes, external PostgreSQL / Redis / S3, secrets and GitOps, air-gapped installs, upgrades, uninstall and troubleshooting. |
| **[Bots & Transports](https://d-nyamkhuu.github.io/voiceplane/bots-and-transports/)** | Authoring bots with `voiceplane-runner` (`prewarm()`, `RunnerArguments`, inline `bot.py` vs Docker), Pipecat client SDK usage, and configuring LiveKit, Daily, WebSocket, Telephony, SmallWebRTC/coturn, SIP, and MOQ. |
| **[Security, Auth & Multi-Tenancy](https://d-nyamkhuu.github.io/voiceplane/security-and-auth/)** | RBAC roles, OIDC/OAuth2, SAML 2.0, SCIM 2.0, tenant namespaces & quotas, NetworkPolicies, `ValidatingAdmissionPolicy`, HMAC signing, webhooks, and audit log exports. |
| **[API & CRD Reference](https://d-nyamkhuu.github.io/voiceplane/api-and-crd/)** | `VoiceAgent` (`voiceagents.voiceplane.io/v1alpha1`) CRD schema, compute profiles, native `/v1/*` & `/auth/*` endpoints, `/v1/public/*` data-plane routes, and webhook event payloads. |
| **[Helm Values Reference](https://d-nyamkhuu.github.io/voiceplane/reference/helm-values/)** | Every chart value with its type, default and description, generated from `values.yaml`. |
| **[Helm Chart Guide](charts/voiceplane/README.md)** | Quick reference for `charts/voiceplane` values, prerequisites, and install examples. |

---

## Development & Tests

```bash
make install          # uv sync --locked (installs all workspace packages editable)
make test             # Run unit + integration tests (pytest)
make lint             # Ruff lint across packages/, tests/, examples/, and scripts/
make dashboard-build  # Type-check & build React + Vite dashboard
make helm-lint        # Lint charts/voiceplane
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for development guidelines and [SECURITY.md](SECURITY.md) for vulnerability reporting and security architecture notes.

## License

Voiceplane is released under the **MIT License**. See [LICENSE](LICENSE) for full license text. The vendored PostgreSQL subchart in [`charts/voiceplane/charts/postgresql`](charts/voiceplane/charts/postgresql/NOTICE) follows the Bitnami chart's layout and is under the Apache License 2.0.
