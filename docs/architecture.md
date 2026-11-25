# Architecture

Voiceplane is a self-hosted Kubernetes control plane and data plane for real-time voice and multimodal AI agents. It separates **session routing and governance** (Gateway), **Kubernetes pod lifecycle orchestration** (Operator), and **in-pod bot execution** (Runner) around a shared Redis/Valkey warm-pool coordinator.

## System Topology

![Voiceplane System Architecture](assets/architecture.svg)

## Core Components

| Component | Package | Responsibility |
|---|---|---|
| **Session Gateway** | `voiceplane-gateway` | Public `/v1/public/*` data plane, native `/v1/*` control plane, `/auth/*` + `/scim/v2/*` identity, warm-pod claiming, per-session HTTP/WS/WebRTC proxy, LiveKit/Daily/SIP/MOQ provisioning, signed webhooks, audit logs, and session analytics. |
| **Kubernetes Operator** | `voiceplane-operator` | Watches `VoiceAgent` (`voiceagents.voiceplane.io/v1alpha1`) CRDs and managed Pods across namespaces, maintains warm buffers (`minAgents`), handles cold-start demand, executes zero-downtime rolling drains, and exports pool Prometheus metrics. |
| **Agent Runner** | `voiceplane-runner` | Lightweight FastAPI shim inside each agent pod (`voiceplane-runner`). Runs `prewarm()` before marking Kubernetes readiness, accepts signed `/activate` and `/stop` commands, hosts WebSocket / SmallWebRTC / WHIP handoffs, streams call timeline events, and reports completion back to the Gateway. |
| **CLI** | `voiceplane-cli` | `voiceplane` Typer CLI backed exclusively by native `/v1/*` and `/auth/*` routes, supporting `voiceplane.toml`, persistent `0600` context config, and `rich` / `plain` / `json` output. |
| **Dashboard** | `dashboard/` | React + Vite control plane UI with a live Voice Playground (LiveKit, WebSocket, SmallWebRTC, SIP), Agents & Pools, Sessions & Call Timeline viewer, AI Providers & Secrets, Webhooks, Organizations, API Keys, Users/RBAC, and Audit Logs. |
| **Common Library** | `voiceplane-common` | Shared Pydantic v2 CRD/API models, Kubernetes label/annotation constants, compute profiles, HMAC signing & KDF helpers, and Redis Lua scripts. |

## Pod Lifecycle Finite State Machine

Every agent pod carries a `voiceplane.io/state` label managed through an explicit FSM:

![Pod Lifecycle Finite State Machine](assets/pod-fsm.svg)

### Warm-Pool Claiming (Sub-200ms Start)
1. The Operator ensures at least `spec.scaling.minAgents` pods of the current revision are booted and in the `warm` state, indexing their metadata in Redis (`voiceplane:warm:{ns}:{agent}:{rev}` and `voiceplane:pod:{ns}:{pod}`).
2. When a caller invokes `POST /v1/public/{agent}/start`, the Gateway executes an **atomic Redis Lua script** (`CLAIM_WARM_POD_LUA`) that:
   - Enforces `spec.scaling.maxAgents` (returning HTTP `429` if saturated).
   - Atomically `SPOP`s one warm pod, records session ownership (`voiceplane:podowner:{ns}:{pod}`), and adds the pod to `voiceplane:active_set:{ns}:{agent}`.
3. If the warm pool is empty (for example, `minAgents = 0` scale-to-zero or burst traffic), the Gateway increments demand in Redis and publishes to `voiceplane:demand`. The Operator spawns a cold-start pod and notifies `voiceplane:ready:{ns}:{agent}` as soon as `prewarm()` completes (bounded by `coldStartTimeoutSeconds`).
4. The Gateway sends a per-pod HMAC-SHA256 signed `POST /activate` to the claimed pod with the session's transport credentials, body payload, and a session-scoped callback token.

### Zero-Downtime Rolling Draining
- `compute_revision(spec)` hashes only pod-template fields (`image`, `env`, `secretRefs`, `resources`, `command`/`args`, `agentProfile`, `codeConfigMap`/`codeSha256`, `nodeSelector`, `tolerations`, `serviceAccountName`, `observability`). Scaling `minAgents`/`maxAgents` never churns running pods.
- When a new revision is deployed:
  - **Warm pods** on the old revision are terminated immediately and replaced by warm pods on the new revision.
  - **Active pods** on the old revision transition to `draining` (protected by `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"`). They are removed from the warm pool and allowed to finish their live call cleanly before terminating.

### Canary Traffic Splitting
- A `VoiceAgent` may define `spec.canary` with a candidate `revision`, `weight` (`0`–`100`), image/config overrides, and optional separate `bot.py` ConfigMap (`voiceplane-code-{agent}-canary`).
- The Operator maintains warm pods for both stable and canary revisions; the Gateway routes `weight%` of new sessions to the canary track (or deterministically when `X-Voiceplane-Canary: canary|stable` is sent).
- Operators can inspect side-by-side metrics via `GET /v1/agents/{name}/canary`, promote (`POST /v1/agents/{name}/canary/promote`), or abort (`PUT /v1/agents/{name}/canary` with `weight: 0`).

### Pod-Per-Session Isolation & Key Derivation
- By default (`reusePolicy: Never`), each voice session gets a fresh pod that exits when the call finishes, eliminating cross-call memory leaks or state contamination.
- The cluster master `VOICEPLANE_INTERNAL_AUTH_SECRET` never enters agent pods. Instead, the Operator injects two **pod-specific HKDF/HMAC-derived keys** (`VOICEPLANE_RUNNER_COMMAND_KEY` for Gateway → Runner and `VOICEPLANE_RUNNER_CALLBACK_KEY` for Runner → Gateway). Compromising one pod cannot spoof commands or completion callbacks for any other pod.
