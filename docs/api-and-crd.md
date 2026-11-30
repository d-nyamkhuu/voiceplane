# API & CRD Reference

## `VoiceAgent` Custom Resource (`voiceagents.voiceplane.io/v1alpha1`)

Defined in [`charts/voiceplane/crds/voiceagent-crd.yaml`](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/crds/voiceagent-crd.yaml) and [`packages/common/voiceplane_common/crd.py`](https://github.com/d-nyamkhuu/voiceplane/blob/main/packages/common/voiceplane_common/crd.py).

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
    # Transfer targets a browser holding only the per-session sessionToken may reach via
    # POST /v1/public/{agent}/sessions/{id}/transfer. Empty (default) = session-token and pk_
    # callers cannot transfer; sk_ keys and operator users are unaffected. Exact targets or "prefix*".
    transferAllowlist: ["+1800555*", "sip:2000@pbx.example.com"]
  observability:
    enableOtel: true
    otlpEndpoint: "" # Optional override for DEFAULT_OTLP_ENDPOINT
    captureTranscripts: false
    captureToolPayloads: false
    autoRecord: false # Opt-in transport-agnostic 16kHz mono WAV recording + optional LiveKit Egress
  # Optional pod/container overrides (subject to agents.allowed* Helm guardrails):
  # command: ["voiceplane-runner"]
  # args: ["--bot", "bot:bot"]
  # serviceAccountName: ""
  # nodeSelector: {}
  # tolerations: []
  # canary: { revision: "...", weight: 10, image: "...", codeConfigMap: "...", codeSha256: "...", note: "..." }
```

Additional `spec.transports` per-agent overrides:

- `transports.livekit`: `url`, `internalUrl`, `secretRef` (per-agent LiveKit server; SSRF-checked).
- `transports.daily`: `apiUrl`, `secretRef` (per-agent Daily key/endpoint; custom `apiUrl` requires per-agent `DAILY_API_KEY`).
- `transports.websocket`: `telephonyProviders` (allowed carrier subset).
- `transports.smallwebrtc`: `iceProvider` (`metered` | `cloudflare` | `xirsys` | `twilio` | `custom_url`), `iceCredentialsUrl`, `secretRef`, `iceServers`, `internalIceServers`.
- `transports.sip`: `domain`, `user`, `transport` (`udp` | `tcp` | `tls`), `secretRef`, `allowSessionOverrides` (default `false`).
- `transports.moq`: `relayUrl`, `internalRelayUrl`, `verifySsl` (default `true`), `allowSessionOverrides` (default `false`).

> **Reserved `spec.env` Prefixes:** Agent environment variable names starting with `VOICEPLANE_`, `RUNNER_`, `OTEL_`, or `POD_` are reserved for platform injection and rejected by `enforce_agent_spec_write`.

### Compute Profiles (`spec.agentProfile`)

| Profile | Requests (CPU / RAM / GPU) | Limits (CPU / RAM / GPU) |
|---|---|---|
| `agent-1x` *(default)* | `500m` / `1Gi` / — | `1000m` / `1Gi` / — |
| `agent-2x` | `1000m` / `2Gi` / — | `2000m` / `2Gi` / — |
| `agent-3x` | `1500m` / `3Gi` / — | `3000m` / `3Gi` / — |
| `agent-gpu-small` | `2000m` / `8Gi` / `1` | `4000m` / `8Gi` / `1` |

Custom overrides in `spec.resources` accept either standard Kubernetes `{requests: {...}, limits: {...}}` maps (`cpu`, `memory`, `ephemeral-storage`, `nvidia.com/gpu`) or flat shorthand (`{"cpu": "1", "memory": "2Gi", "gpu": "1"}`), all governed by tenant `ResourceQuota`.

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

Interactive OpenAPI documentation (`/docs` Swagger UI, `/redoc`, and `/openapi.json`) is gated in FastAPI: enabled by default when `VOICEPLANE_AUTH_MODE=optional` and disabled (`404`) by default when `VOICEPLANE_AUTH_MODE=enforced` (production). Override explicitly with `VOICEPLANE_ENABLE_DOCS=true|false` (Helm: `gateway.enableDocs`). Even when enabled on the Gateway pod (`:8000`), `/docs` and `/openapi.json` are not routed by the public `HTTPRoute`, `Ingress`, or Dashboard Nginx.

### Health & Readiness
- `GET /healthz` — Liveness probe (`{"status": "ok"}`)
- `GET /readyz` — Readiness probe returning `503` only during lifespan startup or graceful shutdown drain (`is_draining()`). Once running, returns HTTP `200` with `{"status": "ready"|"degraded", "checks": {"redis": ..., "database": ...}, "activeWebsockets": N}` so a transient Redis or PostgreSQL blip does not empty the Service.
- Component probes (cluster-internal): Dashboard Nginx `GET /nginx-healthz`; Agent Runner `GET /healthz/live`, `GET /healthz/ready`, and `GET /status`.

### Authentication & Identity (`/auth/*`, `/v1/admin/*`, `/scim/v2/*`)

| Method & Path | Role | Description |
|---|---|---|
| `GET /auth/config` | Public | Auth mode, enabled SSO/SAML/SCIM flags, login URLs. |
| `POST /auth/login` | Public | Local email/password login (sets HttpOnly session cookie). |
| `POST /auth/logout` | Optional | Revoke presented session JWT (cookie or Bearer) if present and clear cookie (safe no-op if unauthenticated). |
| `GET /auth/me` | `viewer` | Current principal, role, `authProvider`, allowed namespaces, default namespace. |
| `POST /auth/change-password` | `viewer` | Rotate own local password (`local` auth provider). |
| `GET /auth/oauth2/login`, `/callback` | Public | OIDC/OAuth2 SSO flow. |
| `GET /auth/saml/metadata`, `/login` (`?relay_state=`), `POST /acs` | Public | SAML 2.0 SP endpoints. |
| `GET/POST/PATCH/DELETE /v1/admin/users[/{id}]` | `admin`+ | Scoped user CRUD (`GET` supports `?cursor=` pagination). |
| `GET/POST/DELETE /v1/admin/scim-tokens[/{id}]` | `system_admin` | SCIM 2.0 provisioning tokens. |
| `GET /scim/v2/ServiceProviderConfig`, `/ResourceTypes`, `/Schemas` | SCIM Token | SCIM 2.0 discovery & schema metadata. |
| `GET/POST/PUT/PATCH/DELETE /scim/v2/Users[/{id}]` | SCIM Token | SCIM 2.0 directory sync (`GET` supports `?filter=`, `?startIndex=`, `?count=`, and RFC 9865 `?cursor=`/`nextCursor`). |
| `GET/POST/DELETE /v1/api-keys[/{id}]` | `viewer` / `operator` / `admin`+ | `GET` requires `viewer+` (`?includeRevoked=`, `?cursor=`); `POST` requires `operator+` for `public` keys (`<= operator`), `admin+` for `private` keys or `role=admin`, and `system_admin` for `role=system_admin`; `DELETE` requires `operator+`. |

### Native Control Plane (`/v1/*`)

| Method & Path | Role | Description |
|---|---|---|
| `GET /v1/overview` | `viewer` | Cluster/namespace summary (agents, pod states, sessions, LiveKit status). |
| `GET /v1/agents` | `viewer` | List `VoiceAgent` resources, `statusMessage`, `generation`, and pool counts. |
| `POST /v1/agents` | `operator` | Create or update a `VoiceAgent` (supports inline `botCode`, `clearBotCode: true`, `note`, and `expectedGeneration` optimistic concurrency returning `409 Conflict` on stale edits). |
| `GET /v1/agents/{name}` | `viewer` | Get a single `VoiceAgent` status, spec, `generation`, and pool counts. |
| `PATCH /v1/agents/{name}/scale` | `operator` | Live-update `minAgents` / `maxAgents`. |
| `POST /v1/agents/{name}/restart` | `operator` | Rolling warm-pool restart (`rolloutNonce`) with zero-downtime active call draining (accepts optional `{"note": "..."}`). |
| `POST /v1/agents/{name}/dialout` | `operator` | Place an outbound call (`livekit_sip`, `twilio`, `telnyx`, or `sip`) and claim a warm pod. |
| `DELETE /v1/agents/{name}` | `operator` | Delete agent, managed code ConfigMaps, and revision history. |
| `GET /v1/agents/{name}/code` | `operator` | Read stored inline `bot.py` and SHA-256 digest. |
| `GET /v1/agents/{name}/revisions` | `viewer` | List immutable deployment revisions with per-revision metrics. |
| `POST /v1/agents/{name}/rollback` | `operator` | Restore a previous revision (`{"revision": "...", "note": "..."}`). |
| `GET/PUT /v1/agents/{name}/canary` | `viewer`/`operator` | Inspect, stage a new or existing canary (`weight`, `revision` or `spec`+`botCode`), or abort (`weight: 0`). |
| `POST /v1/agents/{name}/canary/promote` | `operator` | Promote active canary to 100% stable. |
| `GET /v1/agents/{name}/pods`, `GET /v1/pods` | `viewer` | List managed agent pods, FSM states, and container `waitingReason` / `waitingMessage`. |
| `GET /v1/pods/{pod_name}/logs` | `viewer` | Stream pod logs (`?tail=200&follow=false`). |
| `GET /v1/sessions` | `viewer` | List active and historical sessions (`?agent=&status=&search=&limit=&cursor=` or legacy `?before=`). |
| `GET /v1/sessions/{id}` | `viewer` | Inspect a session record. |
| `GET /v1/sessions/{id}/timeline` | `viewer` | Call timeline summary, turns & events (transcripts/tool I/O redacted for `viewer`). |
| `GET /v1/sessions/{id}/recording` | `viewer` | Recording availability, byte size, duration, `audioUrl`, and LiveKit `egressIds`. |
| `GET /v1/sessions/{id}/recording/audio` | `operator` | Stream or download recorded WAV/audio (`206 Partial Content` `Range`-capable; blocked for `viewer`). |
| `POST /v1/sessions/{id}/transfer` | `operator` | Cold or warm transfer an active session (`{"transferTo": "+1...", "mode": "cold"|"warm"}`). |
| `POST /v1/sessions/{id}/dtmf` | `operator` | Inject outbound DTMF tones (`{"digits": "1w234#"}`) into an active session. |
| `POST /v1/sessions/{id}/stop` | `operator` | Gracefully stop an active session. |
| `POST /v1/sessions/{id}/recording/start` | `operator` | Start opt-in LiveKit Egress call recording (`?audio_only=true&filepath=...`). |
| `POST /v1/sessions/{id}/recording/{egress_id}/stop` | `operator` | Stop an active call recording. |
| `GET /v1/sessions/analytics` | `viewer` | Latency (`avg`, `p50TtfbMs`, `p95TtfbMs`, `p50TtfaMs`, `p95TtfaMs`) and LLM token / TTS char rollups. |
| `GET /v1/secrets` | `operator` | List cluster-local Secret sets (key names only; `?includeExternal=true` includes attachable externally managed `Opaque`/`dockerconfigjson` Secrets). |
| `POST /v1/secrets` | `operator` | Create/update a Secret set (`{"name": "...", "data": {...}}`). |
| `POST /v1/secrets/image-pull` | `operator` | Create/update a `dockerconfigjson` pull secret. |
| `DELETE /v1/secrets/{name}/keys/{key}` | `operator` | Remove a single key from a Secret set. |
| `DELETE /v1/secrets/{name}` | `operator` | Delete a Secret set. |
| `GET /v1/providers`, `POST /v1/providers/configure` | `operator` | Guided AI provider catalog & secret configuration. |
| `POST /v1/providers/{id}/models` | `operator` | Live SSRF-safe model discovery against configured provider keys. |
| `GET/POST/DELETE /v1/projects[/{id}]` | `viewer`/`system_admin` | Multi-tenant namespace provisioning (`GET` supports `?cursor=`). `DELETE` removes the organization's agents, secrets, recordings and data, and its namespace when Voiceplane created it (`namespaceDeleted` in the response). |
| `GET/PUT /v1/quotas[/{namespace}]` | `viewer`/`system_admin` | Per-organization session, monthly minutes, and agent quotas (`GET /v1/quotas` supports `?cursor=`). |
| `GET/POST/DELETE /v1/webhooks[/{id}]` | `viewer`/`operator` | Signed outbound webhook CRUD (`GET` supports `?cursor=`). |
| `POST /v1/webhooks/{id}/test`, `GET /.../deliveries` | `operator`/`viewer` | Test ping and delivery ledger (`attempts`, HTTP status, error; `GET` supports `?cursor=`). |
| `POST /v1/webhooks/{id}/deliveries/{delivery_id}/retry` | `operator` | Replay a failed webhook delivery. |
| `GET /v1/audit-logs`, `/v1/audit-logs/export` | `admin`+ | Query (`?action=&actor=&resource_type=&namespace=&limit=&cursor=`) or stream-export (`?format=csv|json&action=&actor=&resource_type=&namespace=&limit=`) immutable audit trail. Org `admin`s must pass `?namespace=` for an assigned organization; `system_admin` can query/export cluster-wide. |
| `GET/POST/DELETE /v1/sip/trunks[/{id}]` | `admin`+ | LiveKit SIP inbound trunks (`numbers`, `allowedAddresses`, SIP auth, namespace-scoped). |
| `GET/POST/DELETE /v1/sip/outbound-trunks[/{id}]` | `admin`+ | LiveKit SIP outbound termination trunks (`address`, `transport`, `numbers`, SIP auth). |
| `GET/POST/DELETE /v1/sip/dispatch-rules[/{id}]` | `operator`+ | LiveKit SIP dispatch rules binding trunks to room prefixes and target agents. |

### Public Data Plane (`/v1/public/*`, `/ws/*`)

API keys, static keys and dashboard users on these routes need the `operator` role or higher; `viewer` principals get `403`.

| Method & Path | Auth | Description |
|---|---|---|
| `POST /v1/public/{agent}/start` | Public API Key (`pk_`) | Claim warm/cold pod and start a session (supports `?namespace=` or `?org=`). |
| `POST /v1/public/orgs/{org}/{agent}/start` | Public API Key (`pk_`) | Org-scoped session start. |
| `POST /v1/public/{agent}/dialout` | Private API Key (`sk_`) / User JWT (`Bearer`) | Place an outbound PSTN/SIP call. Public (`pk_`) keys are refused: they ship inside client apps (`livekit_sip`, `twilio`, `telnyx`, `sip`; supports `?namespace=` or `?org=`). |
| `POST /v1/public/{agent}/sessions/{id}/transfer` | Session Token / Public Key (allowlisted) / Private Key / User JWT (`Bearer`) | Cold or warm transfer an active session. Every caller is rate-limited (5 req/min per session). `sessionToken` and public (`pk_`) key callers are restricted to `spec.transports.transferAllowlist` and cannot override `headers` or `participantIdentity`. |
| `ANY /v1/public/{agent}/sessions/{id}/{path}` | Session Token / API Key / User JWT (`Bearer`) | Per-session HTTP proxy (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS`, `HEAD`; includes `/api/offer`, `/api/whip`, custom bot routes; never accepts cookies). |
| `GET/POST /v1/public/{agent}/telephony/{provider}/webhook` | Telephony Secret / Carrier Sig | Inbound telephony TwiML/XML/JSON webhook (`?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` or `X-Twilio-Signature`). |
| `GET/POST /v1/public/webhooks/{org}/{agent}/{provider}` | Telephony Secret / Carrier Sig | Org-scoped inbound telephony webhook (`?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` or `X-Twilio-Signature`). |
| `POST /v1/public/webhooks/livekit` | LiveKit Webhook JWT | LiveKit SIP webhook (also mounted cluster-internally at `/internal/livekit/webhook`) that claims a warm agent pod when an inbound SIP call joins a dispatched room. |
| `WS /ws/session/{session_id}?token=...` | One-time Session Token | Generic WebSocket session bridge. |
| `WS /ws/{provider}` | Single-use telephony token (`?token=` or Stream parameter); static secret / public key via `Authorization` header only | Carrier Media Streams WebSocket ingress. |

### Keyset Pagination & Rate/Quota Response Headers
- **Keyset Pagination (`?cursor=` & `X-Next-Cursor`):** List endpoints (`/v1/sessions`, `/v1/audit-logs`, `/v1/admin/users`, `/v1/api-keys`, `/v1/projects`, `/v1/webhooks`, `/v1/webhooks/{id}/deliveries`, `/v1/quotas`) return an opaque `X-Next-Cursor` HTTP response header (exposed via CORS) whenever more rows are available. Pass `?cursor=<value>` on the next request to advance cleanly without offset drift. `/scim/v2/Users` supports RFC 9865 `?cursor=` (`nextCursor` in JSON) in addition to RFC 7644 `?startIndex=`/`?count=`.
- **Quota Exceeded (`429`):** Organization quota rejections include `X-Quota-Type`, `X-Quota-Limit`, and `X-Quota-Used` response headers.
- **Cold-Start Capacity Overload (`503`):** When concurrent cold-start waiters exceed `VOICEPLANE_MAX_COLD_START_WAITERS` (default `500`), the Gateway returns HTTP `503` with `Retry-After: 5`.

### Outbound Webhook Events & Durable Retries
Subscribed webhooks receive signed JSON envelopes (`{"event": "...", "timestamp": 173..., "data": {...}}`) with an idempotency header (`X-Voiceplane-Delivery-Id`) for:

- `session.started`, `session.completed`, `session.error`
- `pool.saturated_429`, `quota.exceeded`
- `agent.deployed`, `agent.rolled_back`, `agent.canary_updated`, `agent.canary_promoted`
- `webhook.test`

Deliveries are persisted in the database and retried automatically on HTTP `408`, `429`, `5xx`, or transport errors up to `VOICEPLANE_WEBHOOK_MAX_ATTEMPTS` (default `5`) with exponential backoff (`2s`, `10s`, `30s`, `120s`). Failed deliveries can also be manually replayed via `POST /v1/webhooks/{id}/deliveries/{delivery_id}/retry`.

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
