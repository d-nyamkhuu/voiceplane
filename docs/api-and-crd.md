# API & CRD Reference

## `VoiceAgent` Custom Resource (`voiceagents.voiceplane.io/v1alpha1`)

Defined in [`charts/voiceplane/crds/voiceagent-crd.yaml`](../charts/voiceplane/crds/voiceagent-crd.yaml) and [`packages/common/voiceplane_common/crd.py`](../packages/common/voiceplane_common/crd.py).

- **API Version:** `voiceplane.io/v1alpha1`
- **Kind:** `VoiceAgent` (plural: `voiceagents`, shortNames: `va`, `vagent`)
- **Scope:** `Namespaced`

### Example Manifest

```yaml
apiVersion: voiceplane.io/v1alpha1
kind: VoiceAgent
metadata:
  name: support-voice-agent
  namespace: voiceplane-agents
spec:
  image: ghcr.io/your-org/support-voice-agent:1.0.0
  imagePullPolicy: Always
  imagePullSecrets:
    - ghcr-creds
  agentProfile: agent-1x
  runnerPort: 8080
  secretRefs:
    - ai-provider-keys
  env:
    - name: LOG_LEVEL
      value: INFO
  scaling:
    minAgents: 2
    maxAgents: 20
    cooldownSeconds: 300
    reusePolicy: Never # Never | Cooldown
    coldStartTimeoutSeconds: 60
  session:
    maxDurationSeconds: 3600
    idleTimeoutSeconds: 300
    drainGracePeriodSeconds: 3600
  transports:
    default: livekit # livekit | daily | websocket | smallwebrtc | sip | moq
    livekit:
      enabled: true
    websocket:
      enabled: true
    smallwebrtc:
      enabled: true
  observability:
    enableOtel: true
    captureTranscripts: false
    captureToolPayloads: false
```

### Compute Profiles (`spec.agentProfile`)

| Profile | Requests (CPU / RAM / GPU) | Limits (CPU / RAM / GPU) |
|---|---|---|
| `agent-1x` *(default)* | `500m` / `1Gi` / — | `1000m` / `1Gi` / — |
| `agent-2x` | `1000m` / `2Gi` / — | `2000m` / `2Gi` / — |
| `agent-3x` | `1500m` / `3Gi` / — | `3000m` / `3Gi` / — |
| `agent-gpu-small` | `2000m` / `8Gi` / `1` | `4000m` / `8Gi` / `1` |

Custom overrides in `spec.resources` allow `cpu`, `memory`, `ephemeral-storage`, and `nvidia.com/gpu` (governed by tenant `ResourceQuota`).

### Managed Pod Labels & Annotations

| Key | Description |
|---|---|
| `app.kubernetes.io/managed-by` | `voiceplane-operator` |
| `voiceplane.io/agent` | `VoiceAgent` name |
| `voiceplane.io/revision` | 10-char pod-template revision hash |
| `voiceplane.io/state` | `pending` \| `warm` \| `active` \| `draining` \| `terminated` |
| `voiceplane.io/session-id` | Active session ID (when claimed) |
| `voiceplane.io/tenant` | `"true"` on provisioned tenant namespaces |
| `voiceplane.io/secret-type` | Marks platform-managed Kubernetes Secrets |
| `voiceplane.io/runner-port` | Runner HTTP port annotation (`8080`) |
| `voiceplane.io/session-started-at` | Session start timestamp annotation |
| `voiceplane.io/drain-started-at` | Rolling-drain start timestamp annotation |
| `voiceplane.io/cooldown-until` | Cooldown deadline annotation (`reusePolicy: Cooldown`) |

---

## Gateway HTTP & WebSocket API

Interactive OpenAPI documentation is served at `/docs` (Swagger UI) and `/openapi.json` on the Gateway.

### Health & Readiness
- `GET /healthz` — Liveness probe (`{"status": "ok"}`)
- `GET /readyz` — Readiness probe verifying Redis and database connectivity (`200` / `503`)

### Authentication & Identity (`/auth/*`, `/v1/admin/*`, `/scim/v2/*`)
| Method & Path | Role | Description |
|---|---|---|
| `GET /auth/config` | Public | Auth mode, enabled SSO/SAML/SCIM flags, login URLs. |
| `POST /auth/login` | Public | Local email/password login (sets HttpOnly session cookie). |
| `POST /auth/logout` | Authenticated | Revoke session JWT and clear cookie. |
| `GET /auth/me` | `viewer` | Current principal, role, allowed namespaces, default namespace. |
| `POST /auth/change-password` | `viewer` | Rotate own local password. |
| `GET /auth/oauth2/login`, `/callback` | Public | OIDC/OAuth2 SSO flow. |
| `GET /auth/saml/metadata`, `/login`, `POST /acs` | Public | SAML 2.0 SP endpoints. |
| `GET/POST/PATCH/DELETE /v1/admin/users[/{id}]` | `admin`+ | Scoped user CRUD. |
| `GET/POST/DELETE /v1/admin/scim-tokens[/{id}]` | `system_admin` | SCIM 2.0 provisioning tokens. |
| `GET/POST/PUT/PATCH/DELETE /scim/v2/Users[/{id}]` | SCIM Token | SCIM 2.0 directory sync. |
| `GET/POST/DELETE /v1/api-keys[/{id}]` | `operator`+ | Scoped public/private API keys. |

### Native Control Plane (`/v1/*`)
| Method & Path | Role | Description |
|---|---|---|
| `GET /v1/overview` | `viewer` | Cluster/namespace summary (agents, pod states, sessions, LiveKit status). |
| `GET /v1/agents` | `viewer` | List `VoiceAgent` resources and pool counts. |
| `POST /v1/agents` | `operator` | Create or update a `VoiceAgent` (supports inline `botCode` and `note`). |
| `GET /v1/agents/{name}` | `viewer` | Get a single `VoiceAgent` status, spec, and pool counts. |
| `PATCH /v1/agents/{name}/scale` | `operator` | Live-update `minAgents` / `maxAgents`. |
| `DELETE /v1/agents/{name}` | `operator` | Delete agent, managed code ConfigMaps, and revision history. |
| `GET /v1/agents/{name}/code` | `operator` | Read stored inline `bot.py` and SHA-256 digest. |
| `GET /v1/agents/{name}/revisions` | `viewer` | List immutable deployment revisions with per-revision metrics. |
| `POST /v1/agents/{name}/rollback` | `operator` | Restore a previous revision (`{"revision": "...", "note": "..."}`). |
| `GET/PUT /v1/agents/{name}/canary` | `viewer`/`operator` | Inspect, configure, or abort (`weight: 0`) a canary rollout. |
| `POST /v1/agents/{name}/canary/promote` | `operator` | Promote active canary to 100% stable. |
| `GET /v1/agents/{name}/pods`, `GET /v1/pods` | `viewer` | List managed agent pods and FSM states. |
| `GET /v1/pods/{pod_name}/logs` | `viewer` | Stream pod logs (`?tail=200&follow=false`). |
| `GET /v1/sessions` | `viewer` | List active and historical sessions (`?agent=&status=&limit=`). |
| `GET /v1/sessions/{id}` | `viewer` | Inspect a session record. |
| `GET /v1/sessions/{id}/timeline` | `viewer` | Call timeline summary & events (redacted for `viewer`). |
| `POST /v1/sessions/{id}/stop` | `operator` | Gracefully stop an active session. |
| `POST /v1/sessions/{id}/recording/start` | `operator` | Start opt-in LiveKit Egress call recording. |
| `POST /v1/sessions/{id}/recording/{egress_id}/stop` | `operator` | Stop an active call recording. |
| `GET /v1/sessions/analytics` | `viewer` | Latency (p50/p95/avg claim, TTFB/TTFA) and token rollups. |
| `GET /v1/secrets` | `operator` | List cluster-local Secret sets (key names only). |
| `POST /v1/secrets` | `operator` | Create/update a Secret set (`{"name": "...", "data": {...}}`). |
| `POST /v1/secrets/image-pull` | `operator` | Create/update a `dockerconfigjson` pull secret. |
| `DELETE /v1/secrets/{name}/keys/{key}` | `operator` | Remove a single key from a Secret set. |
| `DELETE /v1/secrets/{name}` | `operator` | Delete a Secret set. |
| `GET /v1/providers`, `POST /v1/providers/configure` | `operator` | Guided AI provider catalog & secret configuration. |
| `POST /v1/providers/{id}/models` | `operator` | Live SSRF-safe model discovery against configured provider keys. |
| `GET/POST/DELETE /v1/projects[/{id}]` | `viewer`/`system_admin` | Multi-tenant namespace provisioning. |
| `GET/PUT /v1/quotas[/{namespace}]` | `viewer`/`system_admin` | Per-organization session, monthly minutes, and agent quotas. |
| `GET/POST/DELETE /v1/webhooks[/{id}]` | `viewer`/`operator` | Signed outbound webhook CRUD. |
| `POST /v1/webhooks/{id}/test`, `GET /.../deliveries` | `operator`/`viewer` | Test ping and delivery ledger. |
| `GET /v1/audit-logs`, `/v1/audit-logs/export` | `system_admin` | Query or export (`csv`/`json`) immutable audit trail. |
| `GET/POST/DELETE /v1/sip/trunks[/{id}]` | `system_admin` | LiveKit SIP inbound trunks. |
| `GET/POST/DELETE /v1/sip/dispatch-rules[/{id}]` | `system_admin` | LiveKit SIP dispatch rules. |

### Public Data Plane (`/v1/public/*`, `/ws/*`)
| Method & Path | Auth | Description |
|---|---|---|
| `POST /v1/public/{agent}/start` | Public API Key (`pk_`) | Claim warm/cold pod and start a session. |
| `POST /v1/public/orgs/{org}/{agent}/start` | Public API Key (`pk_`) | Org-scoped session start. |
| `ANY /v1/public/{agent}/sessions/{id}/{path}` | Public API Key (`pk_`) | Per-session HTTP proxy (includes `/api/offer`, `/api/whip`, custom bot routes). |
| `GET/POST /v1/public/{agent}/telephony/{provider}/webhook` | Telephony Secret / Carrier Sig | Inbound telephony TwiML/XML/JSON webhook. |
| `GET/POST /v1/public/webhooks/{org}/{agent}/{provider}` | Telephony Secret / Carrier Sig | Org-scoped inbound telephony webhook. |
| `WS /ws/session/{session_id}?token=...` | One-time Session Token | Generic WebSocket session bridge. |
| `WS /ws/{provider}` | Telephony Secret / Carrier Sig | Carrier Media Streams WebSocket ingress. |

### Outbound Webhook Events
Subscribed webhooks receive signed JSON envelopes (`{"event": "...", "timestamp": 173..., "data": {...}}`) for:
- `session.started`, `session.completed`, `session.error`
- `pool.saturated_429`, `quota.exceeded`
- `agent.deployed`, `agent.rolled_back`, `agent.canary_updated`, `agent.canary_promoted`
- `webhook.test`

### Error Response Shape
HTTP errors return structured JSON:
```json
{
  "detail": "Agent 'missing' not found",
  "error": "Agent 'missing' not found",
  "code": "VP-404",
  "status": "404"
}
```
