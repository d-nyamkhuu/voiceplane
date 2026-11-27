# Security, Authentication & Multi-Tenancy

Voiceplane enforces fail-closed authentication, namespace-scoped RBAC, Kubernetes admission guardrails, and cryptographic signing across every control-plane and data-plane boundary.

![Defense-in-Depth and Multi-Tenant Security Boundaries](assets/security-boundaries.svg)

---

## Authentication Modes

### 1. Local Authentication (Default)
- Enabled by `VOICEPLANE_LOCAL_AUTH_ENABLED=true`.
- Passwords are hashed with memory-hard `scrypt` (`n=16384, r=8, p=1`) and a random 16-byte salt.
- On `POST /auth/login`, the Gateway sets an `HttpOnly`, `SameSite=Lax`, `Secure` cookie (`__Host-voiceplane_session`, or `voiceplane_session` when `VOICEPLANE_COOKIE_SECURE=false`). The JWT is never returned in the JSON body.
- `POST /auth/logout` revokes the JWT server-side in Redis (`voiceplane:jwt-revoked:{jti}`) and clears the cookie.
- Disabling a user (dashboard, `PATCH /v1/admin/users/{id}` with `isActive: false`, or SCIM `active: false`) ends every session they hold: tokens issued up to that second are refused for good (`voiceplane:user-sessions-revoked:{userId}`, kept for the JWT lifetime), so re-enabling the account does not revive an old or stolen cookie. A password change or reset also ends old sessions, through the credential fingerprint (`cfp`) every dashboard JWT carries.
- Both IP and email are rate-limited (`VOICEPLANE_RATE_LIMIT_LOGIN_RPM=20`).

### 2. OAuth2 / OIDC SSO
Works with Google, GitHub, Okta, Auth0, Keycloak, Authentik, and Dex:

```yaml
gateway:
  auth:
    oauth2:
      enabled: true
      providerName: "Okta"
      issuerUrl: "https://acme.okta.com/oauth2/default"
      clientId: "..."
      # clientSecret stored in gateway.existingSecret (key: oauth2ClientSecret)
      allowedDomains: "acme.com"
      defaultRole: "viewer"
      adminEmails: "platform-lead@acme.com"
      groupsClaim: "groups"
      groupRoleMapJson: '{"voice-admins":"admin","voice-devs":"operator"}'
      groupNamespaceMapJson: '{"team-sales":["team-sales"],"team-support":["team-support"]}'
```

- By default, `allowOpenRegistration` is `false`: an account is only admitted if it matches `allowedDomains`, `groupRoleMapJson`, or `adminEmails`.
- SSO-provisioned accounts cannot sign in via local password login.

### 3. Enterprise SAML 2.0 SP
Supports Okta, Microsoft Entra ID, Google Workspace, Ping, and Keycloak:
- SP Metadata: `GET /auth/saml/metadata`
- Login initiation: `GET /auth/saml/login`
- Assertion Consumer Service (ACS): `POST /auth/saml/acs`
- Requires a pinned IdP X.509 certificate (`VOICEPLANE_SAML_IDP_X509_CERT`), validates `InResponseTo` against a single-use Redis nonce (`voiceplane:saml:req:*`), rejects replayed assertion IDs (`voiceplane:saml:used:*`), and disables IdP-initiated login by default (`VOICEPLANE_SAML_ALLOW_IDP_INITIATED=false`).

### 4. SCIM 2.0 Automated Provisioning
Mounted at `/scim/v2` (`/ServiceProviderConfig`, `/ResourceTypes`, `/Schemas`, `/Users`):
- Authenticate IdP requests using SCIM bearer tokens created via `POST /v1/admin/scim-tokens` (or static `VOICEPLANE_SCIM_BEARER_TOKEN`, which is cluster-wide).
- Tokens are tenant-scoped: `allowedNamespaces` defaults to the SCIM default namespace; pass `["*"]` explicitly for a cluster-wide IdP. Tokens created before this field existed stay cluster-wide. A token can only grant entitlements for registered namespaces inside its scope, and only sees and changes users inside it. A user whose namespaces all fall outside the token's scope (for example after SAML group mapping moved them to another tenant) returns 404 to that token; give an IdP that provisions several tenants one token per tenant, or a cluster-wide token.
- SCIM only manages IdP-owned accounts (`scim` or `saml`). Local break-glass and OAuth2 accounts are invisible to SCIM and cannot be changed, deactivated or deleted through it. `system_admin` accounts are never touchable.
- PATCH follows RFC 7644 §3.5.2: Entra-style filtered paths (`emails[type eq "work"].value`, `roles[primary eq "True"].value`) and `name.givenName`/`name.familyName` are applied. `remove` on `roles` falls back to the default role. An unsupported path, a missing or unknown `op`, or an invalid value is rejected with 400 (`invalidPath`, `invalidSyntax`, `invalidValue` or `mutability`) instead of being silently ignored.
- Automatically provisions, updates, deactivates, and deprovisions users and their namespace grants from Okta, Entra ID, or JumpCloud.

### 5. Scoped API Keys
Two key types (stored as SHA-256 hashes; plaintext shown once on creation):
- **Public keys (`pk_...`):** Allowed on `/v1/public/*` session start and proxy endpoints within their `allowedNamespaces`.
- **Private keys (`sk_...`):** Allowed on `/v1/*` management endpoints up to their assigned role (`viewer`, `operator`, `admin`, or `system_admin`) and `allowedNamespaces`.
- Key owners cannot escalate above their own role or namespaces; revoking or downgrading a user or deleting a project revokes dependent grants.

---

## RBAC Role Hierarchy

| Role | Scope | Capabilities |
|---|---|---|
| `viewer` | Assigned namespaces | Read agents, pods, logs, revisions, canary status, sessions (timeline transcripts/tool payloads redacted; recording audio blocked), analytics, quotas, webhooks, and projects. Blocked from `/v1/secrets` and `/v1/providers`. |
| `operator` | Assigned namespaces | All `viewer` permissions plus deploy/scale/restart/rollback/canary/delete agents, read/write/unset/delete secrets & AI providers, view unredacted session timelines & stream call recording audio, start/stop/transfer/DTMF/dialout sessions, manage namespace-scoped SIP dispatch rules, manage/replay webhooks, and mint scoped API keys up to `operator`. |
| `admin` | Assigned namespaces | All `operator` permissions plus manage users, API keys, and namespace-scoped inbound/outbound SIP trunks within their own allowed namespaces (cannot create `system_admin` or grant `*`). |
| `system_admin` | Cluster-wide (`*`) | Full cluster governance: create/delete multi-tenant projects (`/v1/projects`), set org quotas (`/v1/quotas/{ns}`), manage SCIM tokens, manage SIP resources across all namespaces, query `?namespace=*`, and view/export immutable audit logs (`/v1/audit-logs`). |

---

## Multi-Tenant Kubernetes Isolation

When a `system_admin` creates a project (`POST /v1/projects` or `voiceplane projects create`):

1. **Namespace Labelling:** Creates/validates the Kubernetes `Namespace` with:
   - `voiceplane.io/tenant: "true"`
   - `pod-security.kubernetes.io/enforce: restricted`
2. **ValidatingAdmissionPolicy (`K8s >= 1.30`):** Prevents the Gateway `ServiceAccount` from creating `RoleBinding`s or operating in any namespace lacking `voiceplane.io/tenant=true`, and from deleting any namespace it did not create (see project deletion below). Reserved namespaces (`kube-system`, `kube-public`, `kube-node-lease`, `voiceplane-system`) are always blocked.
3. **Tenant RBAC:** Binds least-privilege `voiceplane-gateway-tenant` and `voiceplane-operator-tenant` ClusterRoles into the tenant namespace.
4. **Tenant `NetworkPolicy` (`voiceplane-agents-isolation`) & Active-Call `PodDisruptionBudget` (`voiceplane-active-calls-pdb`):**
   - **Ingress:** Only Gateway pods on `runnerPort` (`8080`).
   - **Egress:** Cluster DNS (port `53` + optional `dns.nodeLocalCidrs`), LiveKit (`7880`/`7881` TCP + `7882` single-port UDP mux + `50000-50100` UDP)/Coturn/MOQ control-plane services, Gateway internal callback port, and public internet **excluding** RFC1918, link-local (`169.254.0.0/16` cloud IMDS), Kubernetes API server, and node/kubelet CIDRs.
   - **Disruption Protection:** Provisions a `maxUnavailable: 0` `PodDisruptionBudget` protecting both `active` and `draining` call pods in every tenant namespace.
5. **Resource Quotas & LimitRanges:** Applies `tenantDefaults.resourceQuota` (CPU, RAM, ephemeral storage, `requests.nvidia.com/gpu: "0"`, `count/voiceagents.voiceplane.io: "50"`, zero LoadBalancers/NodePorts/PVCs) and `tenantDefaults.limitRange`.
6. **Tenant Pod Guardrails:** Agent specs cannot set custom `serviceAccountName`, `nodeSelector`, or `tolerations` unless explicitly allowlisted (`agents.allowedServiceAccounts`, `allowedNodeSelectorKeys`, `allowedTolerationKeys`). `secretRefs` must be `Opaque` Secrets; `imagePullSecrets` must be `kubernetes.io/dockerconfigjson`.

When a `system_admin` deletes a project (`DELETE /v1/projects/{id}`), the Gateway fails closed at each step (502, organization kept, safe to retry): it deletes the organization's VoiceAgents and managed Secrets/ConfigMaps, its stored recordings, then **the Kubernetes namespace itself if Voiceplane created it** (labels `voiceplane.io/tenant=true` and `app.kubernetes.io/managed-by=voiceplane-operator`), and finally its database rows (sessions, timelines, revisions, webhooks, grants). The response says `{"deleted": true, "namespaceDeleted": true|false}`. A namespace the Gateway did not create (one a platform team pre-labelled as a tenant and the Gateway adopted), the agents namespace and the release namespace are emptied but kept; the same leftover check refuses to re-adopt one that still holds managed objects. Namespace deletion is asynchronous: until Kubernetes has removed it, registering the same namespace again returns 409 "still being deleted". The Gateway's cluster role has `delete` on namespaces for this, and the admission policy limits it to namespaces carrying both labels above (never `kube-system`, the release namespace or `platform.agentsNamespace`).

---

## Internal Signing, Webhooks & Audit Logs

### Gateway ↔ Runner HMAC-SHA256 Signing (v2)
Every `/activate`, `/stop`, `/dtmf`, `/internal/sessions/{id}/events`, `/internal/sessions/{id}/recording`, and `/internal/sessions/{id}/complete` call is signed with a **pod-specific derived key** (derived from `VOICEPLANE_INTERNAL_AUTH_SECRET` using `voiceplane-runner-command-v1` or `voiceplane-runner-callback-v1`):
- Headers: `X-Voiceplane-Timestamp`, `X-Voiceplane-Nonce`, `X-Voiceplane-Sig-Version: v2`, `X-Voiceplane-Signature`
- Signed message: `{timestamp}.{nonce}.{METHOD}.{path}.{sha256(body)}`
- Enforces a 60-second clock-skew window and Redis nonce deduplication (`voiceplane:intnonce:*`).
- Runner completion/event callbacks additionally require a session- and pod-bound `X-Voiceplane-Callback-Token`.

### Verifying Outbound Webhooks
Outbound webhook requests include:
- `X-Voiceplane-Webhook-Timestamp`: Unix epoch seconds
- `X-Voiceplane-Webhook-Signature`: `sha256=<hex>` where the HMAC-SHA256 is computed over `f"{timestamp}.{raw_body}"` using your webhook signing secret (`whsec_...`).

```python
import hashlib, hmac

def verify_voiceplane_webhook(secret: str, timestamp: str, raw_body: bytes, sig_header: str) -> bool:
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("ascii") + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig_header)
```

### Immutable Audit Logs & SIEM Export
All authentication, RBAC, API key, secret, agent, project, quota, SIP, and recording actions are recorded in an append-only ledger and logged as structured JSON to stdout. Export via:
- `GET /v1/audit-logs?action=...&actor=...&limit=100`
- `GET /v1/audit-logs/export?format=csv|json`
