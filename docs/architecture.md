# Architecture

Voiceplane is a self-hosted Kubernetes control plane and data plane for real-time voice and multimodal AI agents. It separates **session routing and governance** (Gateway), **Kubernetes pod lifecycle orchestration** (Operator), and **in-pod bot execution** (Runner) around a shared Redis/Valkey warm-pool coordinator.

## System Topology

![Voiceplane System Architecture](assets/architecture.svg)

## Core Components

| Component | Package | Responsibility |
|---|---|---|
| **Session Gateway** | `voiceplane-gateway` | Public `/v1/public/*` data plane, native `/v1/*` control plane, `/auth/*` + `/scim/v2/*` identity, warm-pod claiming, per-session HTTP/WS/WebRTC proxy, LiveKit/Daily/SIP/MOQ provisioning, inbound SIP webhook dispatch, outbound PSTN/SIP dialing, live call transfers/DTMF, WAV recording playback, durable signed webhooks, audit logs, and SQL-aggregated session analytics. |
| **Kubernetes Operator** | `voiceplane-operator` | Watches `VoiceAgent` (`voiceagents.voiceplane.io/v1alpha1`) CRDs and managed Pods across namespaces, maintains warm buffers (`minAgents`), handles per-revision cold-start demand, garbage-collects crashed `active_set` slots, executes zero-downtime rolling drains, surfaces pod/quota errors in CRD status, and exports pool Prometheus metrics. |
| **Agent Runner** | `voiceplane-runner` | Lightweight FastAPI shim inside each agent pod (`voiceplane-runner`, plus `voiceplane-runner --dev` for zero-K8s laptop testing). Runs `prewarm()` before marking Kubernetes readiness, accepts signed `/activate`, `/stop`, `/dtmf`, and `/transfer` commands, hosts WebSocket / SmallWebRTC / WHIP handoffs, auto-attaches `SessionTimelineObserver` & optional 16kHz mono WAV call recording, drains active sockets cleanly on `SIGTERM`, and reports completion back to the Gateway. |
| **CLI** | `voiceplane-cli` | `voiceplane` Typer CLI backed exclusively by native `/v1/*` and `/auth/*` routes, supporting `voiceplane dev` (with hot-reload), `voiceplane init`, `voiceplane.toml` (`bot_file` zero-Docker deploys), persistent `0600` context config, canary rollouts, outbound `dialout`/`transfer`/`dtmf`, webhooks, audit export, and `rich` / `plain` / `json` output. |
| **Dashboard** | `dashboard/` | React + Vite control plane UI with a `Cmd/Ctrl+K` command palette, organization switcher, live **Voice Playground** (LiveKit, SmallWebRTC, Daily, WebSocket, 8kHz μ-law/PCM PSTN simulator, SIP, MOQ), Overview, Agents & Pools (with inline bot starter templates, revision diff/rollback, and pod log streaming), Sessions & Call Timeline viewer (with audio waveform player & live transfer/DTMF), AI Providers & Secrets, Webhooks, Organizations, API Keys, Users/RBAC, and Audit Logs (`admin`+ org-scoped, `system_admin` cluster-wide). |
| **Common Library** | `voiceplane-common` | Shared Pydantic v2 CRD/API models, Kubernetes label/annotation constants, compute profiles, HMAC signing & KDF helpers, and Redis Lua scripts. |

## Pod Lifecycle Finite State Machine

Every agent pod carries a `voiceplane.io/state` label managed through an explicit FSM:

![Pod Lifecycle Finite State Machine](assets/pod-fsm.svg)

### Warm-Pool Claiming (Sub-200ms Start)
1. The Operator ensures at least `spec.scaling.minAgents` pods of the current revision are booted and in the `warm` state, indexing their metadata in Redis via `REGISTER_WARM_POD_LUA` (which atomically refuses to re-add any pod already claimed in `voiceplane:podowner:{ns}:{pod}` or `voiceplane:active_set:{ns}:{agent}`).
2. When a caller invokes `POST /v1/public/{agent}/start` (or an inbound SIP call hits `/internal/livekit/webhook`), the Gateway executes an **atomic Redis Lua script** (`CLAIM_WARM_POD_LUA`) that:
   - Enforces `spec.scaling.maxAgents` (returning HTTP `429` if saturated).
   - Atomically `SPOP`s a valid warm pod, records session ownership + claim timestamp, and adds the pod to `voiceplane:active_set:{ns}:{agent}`.
3. If the warm pool is empty (for example, `minAgents = 0` scale-to-zero or burst traffic), the Gateway increments per-revision demand (`voiceplane:demand_rev:{ns}:{agent}:{rev}`) and publishes to `voiceplane:demand`. The Operator spawns a cold-start pod for that exact revision (stable or canary) and notifies `voiceplane:ready:{ns}:{agent}` as soon as `prewarm()` completes (bounded by `coldStartTimeoutSeconds`).
4. The Gateway persists the `SessionRecord` and sends a per-pod HMAC-SHA256 signed `POST /activate` to the claimed pod with the session's transport credentials, body payload, recording flag, and session-scoped callback token.

### Zero-Downtime Rolling Draining & Secret Rotation
- `compute_revision(spec)` hashes only pod-template fields (`image`, `imagePullPolicy`, `imagePullSecrets`, `runnerPort`, `env`, `secretRefs`, `secretDigests`, `rolloutNonce`, `resources`, `command`/`args`, `agentProfile`, `codeConfigMap`/`codeSha256`, `nodeSelector`, `tolerations`, `serviceAccountName`, `session.idleTimeoutSeconds`, `observability`, plus non-default `transports`, `scaling.reusePolicy`, and `session.drainGracePeriodSeconds`). Scaling `minAgents`/`maxAgents` never churns running pods, while updating a referenced Kubernetes Secret via the Gateway/CLI (`secretDigests`) or invoking `POST /v1/agents/{name}/restart` (`rolloutNonce`) automatically triggers a zero-downtime warm-pool rollout.
- When a new revision is deployed (or `SIGTERM` arrives on a pod):
  - **Warm pods** on the old revision are terminated immediately and replaced by warm pods on the new revision.
  - **Active pods** on the old revision transition to `draining` (protected by `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` and a `maxUnavailable: 0` `PodDisruptionBudget` covering both `active` and `draining` pods). Inside the pod, `_DrainAwareUvicornServer` flips `/healthz/ready` to `503` while keeping active WebSocket, telephony, and WebRTC sockets open until the call finishes cleanly.

### Canary Traffic Splitting
- A `VoiceAgent` may define `spec.canary` with a candidate `revision`, `weight` (`0`–`100`), image/config overrides, and optional separate `bot.py` ConfigMap (`voiceplane-code--{agent}-canary`, double hyphen so it never collides with an agent named `{agent}-canary`; truncated with an 8-char hash if over 63 chars).
- The Operator maintains warm pods for both stable and canary revisions; the Gateway routes `weight%` of new sessions to the canary track (or deterministically when `X-Voiceplane-Canary: canary|stable` is sent).
- Operators can inspect side-by-side metrics via `GET /v1/agents/{name}/canary`, promote (`POST /v1/agents/{name}/canary/promote`), or abort (`PUT /v1/agents/{name}/canary` with `weight: 0`).

### Pod-Per-Session Isolation & Key Derivation
- By default (`reusePolicy: Never`), each voice session gets a fresh pod that exits when the call finishes, eliminating cross-call memory leaks or state contamination.
- The cluster master `VOICEPLANE_INTERNAL_AUTH_SECRET` never enters agent pods. Instead, the Operator injects two **pod-specific HKDF/HMAC-derived keys** (`VOICEPLANE_RUNNER_COMMAND_KEY` for Gateway → Runner and `VOICEPLANE_RUNNER_CALLBACK_KEY` for Runner → Gateway). Compromising one pod cannot spoof commands or completion callbacks for any other pod.
