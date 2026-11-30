# Voiceplane

An open-source, 100% self-hosted Kubernetes control plane and data plane for deploying, scaling, and operating real-time [Pipecat](https://github.com/pipecat-ai/pipecat) voice and multimodal AI agents—with **LiveKit** as a first-class transport alongside Daily, WebSockets, Telephony (Twilio/Telnyx/Plivo/Exotel/Vonage/Jambonz/Genesys), SIP Trunking, SmallWebRTC/WHIP, and MOQ.

![Voiceplane System Architecture](docs/assets/architecture.svg)

## Highlights

- **Sub-200ms Warm Pod Pools & Model Pre-Warming:** Keep idle pods booted with `pipecat-ai` + Silero VAD/turn models pre-loaded via `prewarm()`, claim atomically with conditional pod-label patches (no external pool state), replenish automatically, or scale to zero (`minAgents: 0`).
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
- Docker, [`kind`](https://kind.sigs.k8s.io/), `kubectl`, `helm` (>= 3.14), Python 3.12+ with [`uv`](https://docs.astral.sh/uv/), and Node.js 22+ (Node 24 in CI; only needed if rebuilding or testing the dashboard).
- Kubernetes >= 1.30 (for `ValidatingAdmissionPolicy`).

### 1. Boot the Local Cluster

```bash
# Install the local Python workspace and CLI (.venv/bin/voiceplane)
make install

# Create kind cluster, build images, and install charts/voiceplane
make kind-up

# Run end-to-end verification (warm pool, LiveKit /start, proxy, zero-downtime drain)
make kind-e2e

# Enterprise suite (Postgres, OIDC, SAML, SIP, Egress), then the Playwright browser suite that
# clicks through the dashboard (dashboard/e2e/*.spec.ts): local, Dex OIDC and Keycloak SAML
# sign-in; every page; agent deploy/edit/delete, warm-pool scaling, restart, rollback and canary
# abort/promote; a real LiveKit call from the Playground (fake mic, tone bot) and its timeline in
# Sessions; organizations, secrets, pull secrets, API keys, signed webhooks (HMAC checked at a
# sink), SIP trunks and dispatch rules; members, roles, org scoping, disable/enable, password
# changes, viewer and org-admin limits, SCIM tokens; command palette, org switcher, mobile nav
# and audit filters. Every spec names what it creates `ui-…`, and a teardown sweeps leftovers.
# The UI suite needs only Docker (it runs in the Playwright image and port-forwards the test
# IdPs and webhook sink itself); `SKIP_UI_E2E=1` skips it, `make kind-e2e-ui` reruns it alone.
# `VOICEPLANE_UI_TOUR=1 make kind-e2e-ui` also saves desktop + mobile screenshots of every page
# and the key dialogs to dashboard/e2e/.screenshots/ for a visual review. In GitHub Actions the
# same suites run only for releases (`v*` tags, via release.yml), never on pushes or PRs.
make kind-e2e-enterprise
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

---

## Documentation

| Guide | What It Covers |
|---|---|
| **[Architecture](docs/architecture.md)** | System topology, components, Pod FSM, atomic warm-pool claiming, zero-downtime draining, canary rollouts, and per-pod key derivation. |
| **[CLI Reference & `voiceplane.toml`](docs/cli.md)** | Full `voiceplane` CLI command reference (`init`, `dev`, `auth`, `projects`, `deploy`, `agent`, `secrets`, `sessions`, `keys`, `webhooks`, `audit`, `analytics`), `voiceplane.toml` schema, output modes, and CI usage. |
| **[Production Deployment & Helm](docs/deployment.md)** | Hardened Helm installs, `productionGuard`, GitOps (`clientSideRender`), PostgreSQL, `existingSecret`, Gateway API `HTTPRoute`, air-gapped `mirrorRegistry`, SIP, Egress, and monitoring. |
| **[Bots & Transports](docs/bots-and-transports.md)** | Authoring bots with `voiceplane-runner` (`prewarm()`, `RunnerArguments`, inline `bot.py` vs Docker), Pipecat client SDK usage, and configuring LiveKit, Daily, WebSocket, Telephony, SmallWebRTC/coturn, SIP, and MOQ. |
| **[Security, Auth & Multi-Tenancy](docs/security-and-auth.md)** | RBAC roles, OIDC/OAuth2, SAML 2.0, SCIM 2.0, tenant namespaces & quotas, NetworkPolicies, `ValidatingAdmissionPolicy`, HMAC signing, webhooks, and audit log exports. |
| **[API & CRD Reference](docs/api-and-crd.md)** | `VoiceAgent` (`voiceagents.voiceplane.io/v1alpha1`) CRD schema, compute profiles, native `/v1/*` & `/auth/*` endpoints, `/v1/public/*` data-plane routes, and webhook event payloads. |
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

Voiceplane is released under the **MIT License**. See [LICENSE](LICENSE) for full license text.
