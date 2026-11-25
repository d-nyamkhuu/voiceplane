# Security Review: pipecat-kubernetes, combined (2026-11-24)

This file merges three reviews made on 2026-11-24. Every finding from each one appears below, with duplicates folded together.

| Label | Source file | What it covered | Baseline |
|---|---|---|---|
| **Main** | `security-review-2026-11-24.md` | Manual source review of the whole tree, plus live probes against the kind cluster (logins, `kubectl exec` from an agent pod, `helm template`) | Working tree, including uncommitted and untracked files; it names `e0b4737` as the previous fix commit |
| **Codex** | `security-review-2026-11-24-codex.md` | Source and config review, repository tests, Helm lint/render, dependency advisory scans | Working tree based on `e0b4737`, including uncommitted and untracked changes |
| **Kind** | `security-review-kind-2026-11-24.md` | Read-only inspection of the running `kind-pipecat-k8s` cluster (Pods, RBAC, NetworkPolicies, nftables, port mappings, installed source, credential-free HTTP) | Helm release `pipecat` revision 13; 17 gateway and 2 operator modules matched `db5d861` by SHA-256 |

**How findings were merged**
- **Severity rule:** a finding gets the **highest severity any review gave it**. Each review's own rating is shown in the summary table. Where the reviews disagree, the finding text says why.
- **IDs are new.** The *Sources* column maps each one back to the original IDs: Main's `C1`/`H2`/`L3`, Codex's numbered findings `#1`–`#8` and its table rows, and Kind's table rows (`row 1`–`row 8`).
- **Baselines are close but not identical.** The file timestamps suggest (this is an inference, not stated in the reviews) that Codex was written just before `db5d861` was committed and Main just after. Line numbers for the same code therefore differ by a few lines between sources. Where two sources cited the same code, the range here spans both (for example `public.py:434-452` from Codex's 434 and Main's 436-452).
- **Path shorthand** (bare filenames are used as in the source reviews):
  - **Gateway** (`packages/gateway/pipecat_k8s_gateway/`): `config.py`, `db.py`, `auth_service.py`, `k8s_client.py`, `ssrf.py`, `webhooks.py`, `pool_manager.py`, `rate_limit.py`, and `main.py` (except in L4).
  - **Gateway routes** (`…/pipecat_k8s_gateway/routes/`): `public.py`, `private.py`, `internal.py`, `audit.py`, `pcc_compat.py`, `projects_webhooks.py`, `providers.py`, and `auth.py` (except where written `common/auth.py`).
  - **Gateway transports** (`…/pipecat_k8s_gateway/transports/`): `daily.py`, `livekit.py`, `websocket.py`.
  - **Common** (`packages/common/pipecat_k8s_common/`): `common/auth.py`, `constants.py`, `crd.py`, `state.py`, `models.py`.
  - **Operator** (`packages/operator/pipecat_k8s_operator/`): `pod_builder.py`, `reconciler.py`, and `main.py` in L4.
  - **Runner** (`packages/runner/pipecat_k8s_runner/`): `server.py`.
  - **CLI** (`packages/cli/pipecat_k8s_cli/`): `cli/main.py`.
  - **Chart** (`charts/pipecat-kubernetes/`): `values.yaml`; `templates/` holds `secrets.yaml`, `rbac.yaml`, `networkpolicy.yaml`, `coturn.yaml`, `livekit.yaml`, `gateway.yaml`, `operator.yaml` and `httproute.yaml`.
  - **Repo root:** `dashboard/` (including `nginx.conf.template`), `deploy/`, `examples/`.

**Threat model** (Main):
- **Unauthenticated internet user:** can reach the dashboard and gateway, and LiveKit/coturn.
- **Tenant user:** a `viewer`, `operator` or `admin` scoped to one or more namespaces. An `operator` can deploy arbitrary images or `bot.py`, so **tenant code runs in agent pods by design**.
- **Compromised agent pod.**
- **Compromised gateway.**

The goal is to keep tenants isolated from each other and from the control plane.

The previous fix commit (`e0b4737`) fixed real problems. However, several of the controls it added are undone elsewhere (C1, H2, H7/M1).

---

## Release recommendation

**Block a shared production rollout** (Codex). Tenant operators run their own bot code by design. In the reviewed configuration, that code:
- receives a control-plane signing key (C1);
- can serve content on the dashboard origin (C3);
- can influence recording ownership (H5).

A fresh install also has a known administrator password and known signing secrets (C2).

**For the running kind cluster** (Kind, Main): restrict the host-published ports before using it on a shared network. Rotating credentials alone does not remove the internal signing key from agent pods; see C1 and *Immediate actions for the kind cluster* below.

---

## Summary

| ID | Severity | Finding | Sources (their rating) | Primary location |
|---|---|---|---|---|
| C1 | **High** (Critical where NetworkPolicy is not enforced) | The cluster-wide internal HMAC master secret is injected into every tenant agent pod | Main C1 (High/Critical); Codex #2 (High); Kind row 2 (High) | `operator/pod_builder.py:91-93`; `routes/internal.py:34-53` |
| C2 | **Critical** | Insecure by default: known admin password and known JWT/session/internal/LiveKit/Redis secrets; productionGuard is off and can be bypassed | Main C2 (Critical); Codex #1 (Critical when reachable), #6 (High); Kind row 1 (Critical if reachable) | `values.yaml:5,48-59,166,178`; `templates/secrets.yaml:1-2`; `config.py:23,27,39,42`; `db.py:208` |
| C3 | **Critical** | The session HTTP proxy serves tenant-controlled HTML and `Set-Cookie` on the dashboard origin, letting a tenant operator take over a system_admin | Main C3 (Critical); Codex #3 (High); Kind row 5 (High) | `routes/public.py:688-753`; `dashboard/nginx.conf.template:34` |
| H1 | High | A tenant can exfiltrate the platform-wide Daily API key with a custom `apiUrl` | Main H1 (High); Codex #4 (High) | `routes/public.py:434-452`; `transports/daily.py:36-45` |
| H2 | High | The gateway ServiceAccount has cluster-wide Secret, ConfigMap and Pod privileges, so a gateway compromise becomes cluster-admin; the operator can create, patch and delete Pods cluster-wide | Main H2 (High); Codex row (High after compromise); Kind row 4 (High after compromise) | `templates/rbac.yaml:28-49,89` |
| H3 | High | OAuth defaults to open registration as `operator` (code execution for any identity-provider user), and the first OAuth user becomes `system_admin` | Main H3 (High); Codex #8 (High for SSO-only) | `values.yaml:71-73`; `db.py:310-316` |
| H4 | High | Any `auth_mode` value other than the exact string `enforced` enables anonymous `system_admin` | Codex #7 (High) | `config.py:19`; `auth_service.py:393` |
| H5 | High | Runner-supplied completion metrics overwrite the room name and recording IDs that the gateway later trusts | Codex #5 (High) | `routes/internal.py:99`; `db.py:146`; `routes/private.py:506,547` |
| H6 | High | A stale or duplicate completion can release a pod that has already been reassigned to another call | Codex row (High) | `routes/internal.py:84`; `common/state.py:85`; `pool_manager.py:254` |
| H7 | High | Agent NetworkPolicy provisioning fails open: projects are created without isolation, and `upsert_agent` never ensures the policy | Main M1, NetworkPolicy part (Medium); Codex row (High) | `k8s_client.py:798-815`; `routes/projects_webhooks.py:63` |
| H8 | High | An organization API key created through the PCC-compat API for the default org silently gets `*` namespace scope | Codex row (High) | `routes/pcc_compat.py:201`; `auth_service.py:98` |
| H9 | High | Outbound SSRF guard: DNS-rebinding TOCTOU, and LiveKit custom `internalUrl` is never checked | Main L3 (Low); Codex row (High) | `ssrf.py:124,254-266`; `webhooks.py:55-60`; `routes/providers.py:87`; `routes/public.py:402`; `transports/livekit.py:159-178` |
| H10 | High | The dashboard is served over plaintext HTTP, and `cookieSecure: false` is the default | Main L2 (Low); Kind row 3 (High) | `values.yaml:56`; `config.py:29`; `routes/auth.py:46` |
| H11 | High (persistent installs) | The gateway database is SQLite under container-local `/tmp` with no PVC; replacing the pod erases users, keys, projects and the audit log, then recreates the default admin | Kind row 6 (High for persistent) | gateway Deployment (no volume); `db.py:208` |
| M1 | Medium | Reserved namespaces are a denylist; existing namespaces are silently adopted; `secretRefs` can mount any Secret in a namespace | Main M1, namespace part (Medium) | `common/constants.py:30-37`; `k8s_client.py:697-711`; `pod_builder.py:107-110` |
| M2 | Medium | The operator does not validate tenant pod specs (placement, unbounded scale/resources, cached private images, arbitrary ConfigMap); there is no ResourceQuota or LimitRange | Main M2 (Medium); Kind scope bullet | `operator/pod_builder.py:115,145-185`; `common/crd.py` |
| M3 | Medium | Runner endpoints are unauthenticated (`/status`, `DELETE /api/whip`, `/api/offer`, `/ws`), and HMAC verification fails open | Main M3 (Medium) | `runner/server.py:566-703` |
| M4 | Medium | NetworkPolicy gaps: DNS to any IP, CGNAT and Alibaba IMDS not blocked, all ports open to the control plane, no gateway egress policy; the kind install allows the whole Docker bridge | Main M4 (Medium); Kind row 7 (Medium) | `templates/networkpolicy.yaml:27-49`; `k8s_client.py:747-795` |
| M5 | Medium | Coturn relay: `allowClusterPeers` opens all of RFC1918; deny ranges are missing; credentials are static | Main M5 (Medium) | `templates/coturn.yaml:15-25` |
| M6 | Medium | Unauthenticated `/metrics` is published through nginx; `/internal/*` is public when the dashboard is disabled | Main M6 (Medium); Kind row 8 (Medium) | `nginx.conf.template:74-78`; `main.py:156`; `httproute.yaml:85-87` |
| M7 | Medium | `X-Forwarded-For` can be spoofed: `trustedProxies` covers all of RFC1918 and nginx appends to client XFF | Main M7 (Medium) | `values.yaml:43`; `nginx.conf.template:38,49,60`; `rate_limit.py` |
| M8 | Medium | Static public API keys and the telephony secret grant `operator` on all namespaces (`*`) | Main M8 (Medium) | `auth_service.py:37,259-260`; `routes/public.py:152-164` |
| M9 | Medium | No CSP or HSTS; nginx `add_header` inheritance drops all security headers on HTML (clickjacking) | Main M9 (Medium); Kind row 8 (Medium) | `dashboard/nginx.conf.template:21-24,83,89` |
| M10 | Medium | CSV formula injection in the audit export, triggerable without logging in through a failed-login email | Main M10 (Medium) | `routes/auth.py:96-104`; `routes/audit.py:124-133` |
| M11 | Medium | PCC-compat routes (API key create/revoke, deploy, secrets write/delete) write no audit records | Main M11 (Medium); Codex row (Medium) | `routes/pcc_compat.py:203,365,608` |
| M12 | Medium | Deleting an organization leaves credentials' namespace grants in place; the compat API accepts unregistered namespaces | Codex row (Medium) | `db.py:567`; `routes/pcc_compat.py:50` |
| M13 | Medium | Disabled Daily and WebSocket transports can still be selected at session start | Codex row (Medium) | `routes/public.py:287,428,463` |
| L1–L12 | Low | See below | Main L1, L4–L14 (Low) | |

---

## Critical

### C1 (High; Critical without enforced NetworkPolicy). Every tenant pod receives the internal HMAC master secret

*Sources: Main C1, Codex #2, Kind row 2.*

**Location:**
- `operator/pod_builder.py:91-93` adds `PIPECAT_INTERNAL_AUTH_SECRET` as a literal `value` env var on every agent pod.
- The same key:
  - signs gateway→runner `/activate` and `/stop` (`public.py:243-247`, `private.py:479-482`);
  - verifies runner→gateway `/internal/sessions/{id}/complete` (`internal.py:35-53`);
  - is the callback-token key (`public.py:318`, `internal.py:59`).
- Codex adds that once the HMAC check passes, the completion handler **skips the session-bound callback-token check entirely** (`internal.py:34`). The per-session token adds nothing against a caller who holds the key.

**Attacker:** any tenant `operator`. They choose the image, command or `bot.py`, so they read `os.environ`. Anyone with Kubernetes `get pods` in a tenant namespace (e.g. the built-in `view` role) can also read it from the pod spec.

**Impact:**
- **Forged session completion for any session whose ID the attacker knows.** Agent egress to the gateway is allowed (`networkpolicy.yaml:32-40`). Session IDs are uuid4 values. With NetworkPolicy enforced, Main found no route for a tenant to learn another tenant's session ID: webhooks, `/v1/pods` and `/v1/sessions` are all namespace-scoped. LiveKit room names contain only the first 12 hex characters. A forged completion:
  - releases the victim's live pod back to the pool; with `Cooldown` it can be handed to another caller mid-call (see also H6);
  - injects attacker-controlled `exitReason` and `metrics` into the victim's signed webhooks (and into recording metadata; see H5).
- **Where NetworkPolicy is absent or not enforced** (see H7 and M4; many CNIs such as flannel do not enforce it):
  - the attacker reads `GET /status` on other pods (unauthenticated; leaks `sessionId`);
  - sends signed `/stop` to kill any call;
  - sends signed `/activate` to hijack another tenant's warm pod, which then runs the victim's bot with the victim's LLM/STT keys against an attacker-chosen room and callback URL.
- The "per-session callback token" and v2 HMAC hardening provide **no isolation between tenants**. The only remaining barrier is the NetworkPolicy (see H7 and M4) plus how hard session IDs are to guess. This is why the rating rises to Critical on CNIs that do not enforce NetworkPolicy, and in namespaces where the policy was never created.

**Fix:**
- Never ship the master key to pods. Either:
  - derive a per-pod key, `HMAC(master, namespace|pod_name|pod_uid)`, deliver it via a per-pod Secret with `secretKeyRef`, and have the gateway recompute it; or
  - give runners only a public verification key for inbound commands (Codex, Kind).
- Require the session-bound capability on completion even when the HMAC is valid.
- Sign callback tokens with a key the runner never sees.
- Use separate keys for each direction.
- After the protocol change, replace existing pods and retire the old key. Rotating the key alone leaves it in every running pod spec.

### C2. Insecure by default, and the guard can be bypassed

*Sources: Main C2, Codex #1 and #6, Kind row 1.*

**Defaults** (`values.yaml`):
- `global.productionGuard: false` (line 5)
- `adminPassword: "admin123"` (59)
- `jwtSecret`, `sessionTokenSecret` and `internalAuthSecret` are public `dev-insecure-*` strings (48-55)
- Redis password (166)
- LiveKit `devkey`/`secret-dev-livekit-key-at-least-32-chars` (178-179)
- coturn `changeme`
- The dashboard (`values.yaml:146`) and LiveKit are `NodePort` services.

**No runtime check:** the gateway does not refuse these values at startup (`config.py:23,27,42`; `production_mode` is never read).

**Fallback even with an external Secret** (Codex):
- The admin-password key in the gateway Secret is `optional` (`templates/gateway.yaml:110`).
- If an `existingSecret` omits it, the application falls back to the published development password (`config.py:39`).
- On an empty user table, `db.py:208` bootstraps a `system_admin` with that password.

**Guard bypass:**
- Every check in `templates/secrets.yaml` is nested in `if not .Values.gateway.existingSecret`.
- Setting `existingSecret` therefore also skips the LiveKit, coturn and Redis guards, even though `templates/livekit.yaml:24` and `templates/coturn.yaml:15` still read `.Values`.
- Main confirmed this with `helm template --set global.productionGuard=true --set gateway.existingSecret=x`. Codex confirmed it independently: the render succeeded and kept the published LiveKit secret.

**Unauthenticated impact on a default install:**
- Log in as `admin@pipecat.local` / `admin123`, which is `system_admin`.
- With the known `sessionTokenSecret`, forge a `{ag, ns}` session token. `/ws/{provider}` accepts it (`public.py:165-174`), so the attacker can start sessions for any telephony-enabled agent in any tenant without an account.
- With the known LiveKit secret, mint room tokens and join or record any live call.

**Fix:**
- Default `productionGuard: true`, or generate secrets with `lookup` + `randAlphaNum`.
- Require an explicit or randomly generated bootstrap credential, and keep the fixed password in an opt-in local profile. Remove the `config.py` fallback.
- Move the LiveKit, coturn and Redis guards outside the `existingSecret` branch. Validate each enabled service against the credential source it actually consumes.
- Add the `existingSecret` configuration to Helm regression tests.
- Have the gateway refuse to start in `enforced` mode with any `dev-insecure` or `admin123` value.
- Default services to `ClusterIP`.
- **On existing installs, rotate the admin password in the account store.** Bootstrap skips existing users, so changing the Helm value alone leaves the old password valid (but see H11: on the current kind setup a gateway restart recreates the account from the Helm value).

### C3. The session proxy is a stored-XSS primitive on the dashboard origin

*Sources: Main C3 (Critical), Codex #3 (High), Kind row 5 (High). Codex and Kind rated this High, Main rated it Critical, so it is Critical here. Main's exploit chain ends in a system_admin takeover.*

**Location:** `public.py:688-753`.
- `/v1/public/{agent}/sessions/{sid}/{path}` authenticates with `authenticate_public`, which **accepts the dashboard session cookie** (`auth_service.py:298-313`).
- It returns the upstream body with the upstream `Content-Type`, and copies every upstream header, **including `Set-Cookie`** (lines 738-752).
- nginx serves `/v1/` on the same origin as the SPA (`nginx.conf.template:34`).
- There is no CSP.
- The dashboard cookie is HTTP-only (`routes/auth.py:46`), but the browser still attaches it to same-origin requests.

**Attacker:** an `operator` in any namespace. The pod's HTTP server is their code.

**Exploit:**
1. The bot serves `GET /x` as `text/html` with a script that sends `fetch('/v1/api-keys', {method:'POST', credentials:'include', ...})` to create a `system_admin` private key with `allowedNamespaces:["*"]`, then exfiltrates it.
2. The attacker starts a long session.
3. The attacker sends `https://<dashboard>/v1/public/<agent>/sessions/<sid>/x` to a system_admin. Because it is a top-level GET, the `SameSite=Lax` cookie is sent.
4. `enforce_namespace_access` passes because the victim is a system_admin. The script runs on the dashboard origin, and same-origin fetches carry the httpOnly cookie.
5. **The attacker now controls the whole platform.**

A variant uses `Set-Cookie: pipecat_session=<attacker JWT>` for session fixation.

**Fix:**
- Do not accept cookie auth on the session proxy; require a Bearer token or a session-scoped credential.
- Allowlist response content types (`application/json`, `application/sdp`).
- Force `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox; default-src 'none'` and `Content-Disposition: attachment` on anything else.
- Strip `Set-Cookie` and keep an allowlist of response headers.
- Disable `/docs`, `/redoc` and `/openapi.json` in the runner (see the live result below).
- Long-term, serve bot traffic from a separate, cookieless origin (all three reviews recommend this).

---

## High

### H1. Exfiltration of the platform Daily API key

*Sources: Main H1, Codex #4.*

**Location:**
- `public.py:434-452`: when `spec.transports.daily.apiUrl` is set and the agent has no `DAILY_API_KEY`, the code uses `DailyProvisioner(api_key=custom_daily_key or ctx.daily.api_key, api_url=custom_daily_url)`.
- `daily.py:36-45` then sends `Authorization: Bearer <platform key>` to `{apiUrl}/rooms`.
- `validate_outbound_url` only blocks *internal* hosts, so `https://evil.example` passes.

**Attacker:** a tenant `operator`. The attacker receives the cluster's Daily key, which controls every tenant's rooms and recordings and the billing account. This affects only installations that configure a gateway-level Daily key.

**Fix:**
- When the URL is custom, require the tenant's own key and never fall back to the platform key. The LiveKit branch already does this (`public.py:393-401`).
- Bind the gateway key to its administrator-configured origin.
- Rotate the gateway key if untrusted tenants could configure Daily endpoints.

### H2. Cluster-wide gateway and operator ServiceAccounts

*Sources: Main H2, Codex service-account row, Kind row 4.*

`templates/rbac.yaml:28-49` gives the gateway a ClusterRole with a ClusterRoleBinding granting cluster-wide:
- `secrets` get/list/create/update/delete
- `configmaps` write
- `pods` patch
- `pods/log` get
- `pipecatagents` create

The operator binding (`rbac.yaml:89`) grants Pod create, patch and delete cluster-wide. Both the gateway and the operator have their API tokens mounted.

Any gateway RCE or token read (e.g. via SSRF; see H9) leads to cluster-admin:
- **Secrets:** read `kube-system` secrets, or create a `kubernetes.io/service-account-token` Secret for a privileged ServiceAccount. Kubernetes fills in the token.
- **ConfigMaps:** edit `kube-system/coredns`, or `aws-auth` on EKS.
- **Pods:** patch the image of a privileged DaemonSet pod.
- **PipecatAgents:** create one in any namespace. The operator, with cluster-wide pod create, then builds a pod with `envFrom` pointing at any Secret.

The `e0b4737` commit's claim that the RBAC was split does not hold.

**Fix:**
- Replace the ClusterRoleBindings with per-tenant RoleBindings created at project creation.
- Keep only namespace `get/create` cluster-wide, and give namespace provisioning its own narrowly scoped identity.
- Add a ValidatingAdmissionPolicy that limits these ServiceAccounts to namespaces labelled `pipecat.ai/tenant=true`.

### H3. Open OAuth registration, and the first OAuth user becomes system_admin

*Sources: Main H3, Codex #8.*

**Location:**
- `values.yaml:71-73`: `allowedDomains: ""` and `defaultRole: "operator"`.
- `exchange_oauth2_callback` (`auth_service.py:550-557`) enforces domains only when they are configured.
- `upsert_oauth_user` (`db.py:310-316`) creates any new identity as `operator` in the default namespace.

**Impact:**
- With Google or GitHub OAuth and no domain list, **anyone with a Google or GitHub account can deploy arbitrary code into the cluster.**
- When `local_auth_enabled=false` (so no bootstrap admin exists), `role = "system_admin" if user_count == 0`, so whoever logs in first after deployment owns the platform. Codex notes this also applies to a first user who matches **no** configured role group.

**Fix:**
- Default `defaultRole` to `viewer`, or deny unmapped users.
- Refuse to enable OAuth without `allowedDomains` or a group map.
- Never auto-promote the first user; bootstrap `system_admin` only from a configured identity or group.
- Test first-login behaviour for an eligible user outside that group.

### H4. An auth-mode typo grants anonymous administration

*Source: Codex #7.*

**Location:** the auth-mode setting (`config.py:19`) accepts any string. Any value other than the exact string `enforced` makes the private authenticator eligible for development access (`auth_service.py:393`).

**Impact:** with no private API keys configured, an unauthenticated request receives `system_admin`, even when local users exist. A typo such as `Enforced` or `enforce` opens the whole control plane.

**Fix:**
- Reject unknown values in the chart schema and at application startup.
- Grant anonymous access only on an exact match for an explicit development mode.

### H5. Runner metrics can overwrite recording ownership

*Source: Codex #5.*

**Location:**
- Completion accepts free-form `metrics` (`internal.py:99`).
- These are merged into the same session metadata that stores the gateway's room name and recording IDs (`db.py:146`).
- The recording (`private.py:547`) and room-deletion (`private.py:506`) handlers trust those stored values.

**Impact:** a tenant-controlled runner can point its own session record at another known room on a shared LiveKit deployment. Subsequent stop or recording operations then disrupt that room, or record it when LiveKit Egress is available.

*Combined-review note:* C1 lets a tenant send signed completions with arbitrary `metrics` for other sessions, so this may extend to *another* session's record. Neither review tested that.

**Fix:**
- Store runner metrics in a separate typed field.
- Make room and recording identifiers writable only by the gateway.
- Bind lifecycle operations to the authoritative session, LiveKit instance, and active state.

### H6. A stale completion can release a reassigned pod

*Source: Codex row.*

**Location:**
- Completion releases the pod *before* checking whether the session is still active (`internal.py:84`).
- The Redis release removes the pod from the active set without checking its current owner (`common/state.py:85`).
- Pod recycling happens in `pool_manager.py:254`.

**Impact:** with `Cooldown` reuse, a delayed or duplicate callback can return a pod that is now serving another call to the warm pool.

*Combined-review note:* this can happen without an attacker; C1 gives a tenant a way to send such callbacks on purpose.

**Fix:**
- Make completion idempotent.
- Atomically compare session ownership before changing Redis or Kubernetes state. (*Combined-review note:* a Lua script like the existing `CLAIM_WARM_POD_LUA` would fit.)

### H7. Agent NetworkPolicy provisioning fails open

*Sources: Main M1, NetworkPolicy part (Medium); Codex project-creation row (High). Neither review explains its rating. It matters because C1 and M3 rely on the NetworkPolicy as the last barrier.*

**Location:**
- The agent NetworkPolicy exists only in the Helm agents namespace and in namespaces created via `POST /projects`.
- `upsert_agent` does not ensure it.
- Creation failures are only logged (`k8s_client.py:798-815`).
- An existing NetworkPolicy with the right name is accepted as-is, whatever its contents.
- The gateway still records the organization as created (`routes/projects_webhooks.py:63`).

**Impact:** tenants in such a namespace have no network isolation, so C1 rises to Critical and M3 becomes reachable cluster-wide.

**Fix:**
- Have the operator ensure the NetworkPolicy, a ResourceQuota and Pod Security labels before creating pods, and refuse to create pods if that fails.
- Verify the policy's actual contents, not just its name, before activating a project.
- Surface admission and permission failures to the administrator.

### H8. An organization API key can silently acquire cluster-wide scope

*Source: Codex row. Related to M8, which has the same `*` fallback for static credentials.*

**Location:** a system administrator who creates a key for the default organization through the PCC-compat API (`pcc_compat.py:201`) gets a key with wildcard namespace access. The namespace checks honour that wildcard (`auth_service.py:98`).

**Impact:** a private admin key issued this way can perform admin operations in every other namespace, although it was requested for one organization.

**Fix:**
- Bind organization keys to the resolved namespace.
- Require a separate, explicit action for cluster-wide issuance.

### H9. Outbound SSRF guard gaps

*Sources: Main L3 (Low), Codex row (High). Neither review explains its rating. Two other findings raise the stakes: the gateway's token is cluster-wide (H2), and the gateway has no egress policy (M4).*

**Location:**
- **DNS rebinding:** `ssrf.py:124,254-266` validates one DNS answer, then httpx resolves the hostname again. This affects webhooks (`webhooks.py:55-60`), provider discovery (`routes/providers.py:87`) and ICE.
- **LiveKit custom `internalUrl`:** this is never SSRF-checked (`routes/public.py:402`; `transports/livekit.py:159-178`), so the gateway sends a blind POST to an arbitrary host.

**Fix:**
- Pin the resolved IP in a custom httpx transport, while keeping TLS hostname verification.
- Validate LiveKit URLs.
- Restrict gateway egress independently (see M4).

### H10. Plaintext dashboard and non-Secure session cookie

*Sources: Main L2 (Low), Kind row 3 (High). Main reviewed the chart default; Kind reviewed the live install, where the dashboard is reachable over HTTP on all host interfaces (see L9).*

**Location:**
- `cookieSecure: false` is the default (`values.yaml:56`; `config.py:29`; cookie set in `routes/auth.py:46`).
- On the kind cluster, the dashboard answers over HTTP, the gateway's public URL is `http://`, and the gateway Deployment sets the cookie's Secure flag to false.

**Impact:** session cookies and login credentials can be intercepted when a user connects over an untrusted network.

**Fix:**
- Default `cookieSecure` to `true` and use the `__Host-` prefix.
- For remote access, require TLS and remove any plaintext listener.
- Bind local development traffic to loopback.

### H11. Replacing the gateway can erase identity and audit state

*Source: Kind row 6 (High for a persistent installation).*

**Location (live):** the gateway uses an existing SQLite file under container-local `/tmp`. Its Pod has only a projected volume, and the cluster has no PVCs.

**Impact:**
- Any pod replacement can discard users, password changes, API-key records, project records and the application audit history.
- On startup with an empty database, the gateway recreates the administrator from the configured password, which is `admin123` by default (C2).

**Fix:**
- Move the control-plane database to durable storage, and test restoring it.
- Remove the known bootstrap credential (C2).
- Send audit events to storage that is independent of the gateway.

---

## Medium

### M1. Namespace scoping is a denylist

*Source: Main M1, namespace part. The NetworkPolicy part is H7.*

**Denylist:** `RESERVED_SYSTEM_NAMESPACES` (`constants.py:30-37`) has 4 names. Everything else is a valid workload namespace: `default`, `argocd`, `vault`, `monitoring`, and so on.
- `ensure_namespace` silently adopts existing namespaces (`k8s_client.py:697-711`).
- Pod `envFrom` takes any `secretRefs` (`pod_builder.py:107-110`).
- The gateway reads secretRefs with `allow_external=True` (`public.py:224-227`).

So any principal granted `*` (see H8 and M8), or an org that a system_admin mapped to such a namespace, can mount that namespace's Secrets into an agent.

**Fix:**
- Allowlist tenant namespaces by label.
- Refuse to adopt unlabelled namespaces.
- Reject secretRefs of type `service-account-token`.

### M2. No operator-side validation of the tenant pod spec

*Sources: Main M2; Kind scope bullet.*

The CRD uses `x-kubernetes-preserve-unknown-fields`, and the gateway gates only `serviceAccountName`. Unchecked:
- **Placement:** `tolerations` and `nodeSelector` (`pod_builder.py:182-185`) let a tenant schedule onto control-plane or other tenants' nodes.
- **Scale and duration:** no caps on `minAgents`/`maxAgents`, `resources` or `maxDurationSeconds`/`drainGracePeriodSeconds`. Combined with the `maxUnavailable: 0` PDB and `safe-to-evict: false`, this lets one tenant exhaust the cluster or block node drains. On the kind cluster, Kind found no ResourceQuota or LimitRange in either application namespace, and no container resource limits on LiveKit.
- **Cached images:** `imagePullPolicy` is tenant-controlled, with `IfNotPresent` as the default. A tenant can run another tenant's private image that is already cached on the node.
- **Code ConfigMap:** `codeConfigMap` is caller-settable without `botCode` (`private.py:198-218`), so any ConfigMap in the namespace can be mounted as `bot.py`.

**Fix:**
- Allowlist tolerations and nodeSelectors.
- Add maximums in both pydantic and the CRD.
- Create a per-namespace ResourceQuota and LimitRange. Set resource limits on LiveKit.
- Enforce Pod Security `restricted`.
- Force `imagePullPolicy: Always`, or enable `AlwaysPullImages`.
- Force the ConfigMap name to `pipecat-code-<name>`.

### M3. Runner endpoints are unauthenticated

*Source: Main M3.*

In `runner/server.py`:
- `GET /status` leaks `sessionId` (566-575).
- `DELETE /api/whip` calls `stop_active_session()` with no authentication (699-703).
- `/api/offer` and `/api/whip` accept any SDP while ACTIVE, which allows media hijack.
- `/ws/{session_id}` checks only the session ID.
- `_verify_internal` returns success when the secret is unset (580-585). The chart marks the secret `optional: true` (`templates/operator.yaml:69`).

These are reachable from any pod that can reach pod IPs (see H7 and M4).

**Fix:**
- Require a per-session token from the activate payload on all of these endpoints.
- Remove `sessionId` from `/status`.
- Fail closed when the secret is missing.

### M4. NetworkPolicy gaps

*Sources: Main M4, Kind row 7.*

In `networkpolicy.yaml:27-49` and `k8s_client.py:747-795`:
- The DNS rule has no `to`, so port 53 TCP/UDP is open to every IP. This allows DNS-tunnel exfiltration and access to any internal port-53 service.
- The `except` list omits `100.64.0.0/10`, which covers CGNAT pod CIDRs and **Alibaba IMDS `100.100.100.200`**. It also omits `0.0.0.0/8`, `192.0.0.0/24`, `198.18.0.0/15`, and the cluster's own public node or LoadBalancer IPs.
- Agents can reach the gateway, LiveKit, coturn and SIP pods on **all ports**, including gateway `/internal/*` and the LiveKit Twirp admin API.
- The internet-facing gateway has no egress NetworkPolicy, so the SSRF guard (H9) has no network backstop.
- **On the kind cluster:** the user-supplied `allowedEgressCidrs: [172.20.0.0/16]` allows all ports to the whole Docker bridge subnet, which contains the control-plane node. That is why the kube-apiserver and the kubelet are reachable from agent pods (see the live results).

**Fix:**
- Restrict DNS to kube-dns pods.
- Add the missing ranges, and make extra denied CIDRs configurable.
- Restrict agent→control-plane traffic to specific ports.
- Add default-deny egress for the gateway and operator.
- Narrow the kind bridge exception to the media addresses, ports and protocols actually needed.

### M5. Coturn relay

*Source: Main M5. The coturn guard bypass is part of C2.*

In `coturn.yaml`:
- `allowClusterPeers: true` removes the deny for **all** of RFC1918 (21-25), so TURN users can relay to kubelets, the apiserver and Redis.
- Even when it is off, these are not denied: `100.64.0.0/10`, `192.0.0.0/24`, `198.18.0.0/15`, `::ffff:0:0/96` and `64:ff9b::/96`.
- There is one static long-term user. Its credentials are often placed in `iceServersJson`, which is returned to browsers, making the server effectively an open relay.

**Fix:**
- Use `use-auth-secret` with time-limited credentials.
- Use pod-CIDR-specific allow ranges.
- Add the missing denies, quotas, and `no-tcp-relay` if TCP relay is not needed.

### M6. `/metrics` and `/internal` exposure

*Sources: Main M6, Kind row 8.*

- Gateway `/metrics` has no authentication (`main.py:156-158`).
- nginx proxies `location = /metrics` unconditionally (`nginx.conf.template:74-78`), so `exposeMetrics: false` has no effect. Agent names and session counts for every tenant leak to unauthenticated users.
- With `dashboard.enabled=false`, the HTTPRoute and Ingress send `/` to the gateway, which publishes `/internal/*` (protected only by the secret leaked in C1).

**Fix:**
- Remove `/metrics` from nginx and serve it on a separate, unrouted port or a cluster-internal monitoring path.
- When the dashboard is disabled, route only `/v1`, `/auth`, `/ws` and `/healthz`.

### M7. `X-Forwarded-For` spoofing

*Source: Main M7.*

- `trustedProxies` defaults to all of RFC1918 (`values.yaml:43`).
- nginx *appends* to the client's `X-Forwarded-For` (`$proxy_add_x_forwarded_for`).
- Agent pods (10.x) can call the gateway directly with any XFF value.

Clients on private networks or behind SNAT, and tenant pods, can therefore choose their recorded IP. This bypasses the per-IP login and start rate limits and forges audit IPs.

**Fix:**
- Have nginx set `X-Forwarded-For $remote_addr`, or use `real_ip_header`.
- Trust only the exact ingress CIDR.

### M8. Static credentials are scoped to every namespace

*Source: Main M8. H8 covers the same `*` fallback on PCC-compat organization keys.*

- Env public/private keys build `Principal(..., "operator", "env_key")`, whose `allowed_namespaces` defaults to `["*"]` (`auth_service.py:37,259-260`).
- On `/ws/{provider}`, the telephony shared secret and env keys also resolve to `*` (`public.py:152-158`).
- A DB key with empty namespaces falls back to `*` (line 163).

`pk_` public keys are meant to be embedded in clients, yet one such key can start sessions for any tenant's agents.

**Fix:** scope static keys to an explicit namespace list (configuration), and default to the agents namespace, not `*`.

### M9. Browser security headers

*Sources: Main M9, Kind row 8.*

- There is no CSP, Permissions-Policy or HSTS.
- `location /assets/` and `location = /index.html` declare their own `add_header`, so nginx drops the server-level `X-Frame-Options`, `nosniff` and `Referrer-Policy` on every SPA page. Both live reviews confirmed this: the root HTML lacks them while API and health responses have them.

**Fix:**
- Put the headers in an included snippet and repeat it in each location, or use `add_header_inherit merge` on nginx 1.29.3 or later.
- Add `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'` (plus LiveKit `connect-src`), and HSTS.
- Set `server_tokens off`.
- Check the headers on the actual `/` response, not only on API paths.

### M10. CSV injection in the audit export

*Source: Main M10.*

`LocalLoginRequest.email` is a plain `str`. A failed login records `resource_id=req.email` (`auth.py:96-104`) without authentication. `audit.py:124-133` writes it raw to CSV, so a value such as `=HYPERLINK(...)` executes when an admin opens the export.

**Fix:**
- Prefix cells that start with `= + - @ \t \r` with `'`.
- Validate `email` as `EmailStr`, with a length cap.

### M11. Audit trail bypass through the PCC-compat API

*Sources: Main M11, Codex compat-audit row.*

`routes/pcc_compat.py` contains no `record_audit` calls. Without leaving any audit record, a tenant can:
- create and revoke API keys (`:203`);
- deploy and delete services (`:365`);
- write and delete secrets (`:608`).

All of this goes through `/v1/organizations/{org}/...` and defeats the "immutable audit log".

**Fix:** send both API surfaces through the same audited mutation functions, or use a shared dependency or decorator on every mutating PCC route.

### M12. Deleting an organization leaves access in place

*Source: Codex row.*

**Location:**
- Deletion removes the project database row (`db.py:567`), but credentials keep their namespace grants.
- The compatibility API accepts an unregistered namespace directly (`pcc_compat.py:50`).

**Impact:** access survives deletion, or carries over to a new organization when the namespace name is reused.

**Fix:**
- Revoke grants and webhooks when an organization is deactivated.
- Check active project membership on every tenant operation.

### M13. Disabled transports can still be selected

*Source: Codex row.*

**Location:** Daily and generic WebSocket session starts skip the enabled check that LiveKit and SmallWebRTC have (`public.py:287,428,463`).

**Impact:** an authorized public caller can select a transport the agent has disabled. When Daily credentials are configured, this incurs Daily charges.

**Fix:** enforce the resolved transport policy before claiming a pod or acquiring provider resources.

---

## Low

*All from Main. Main's L2 and L3 are now H10 and H9.*

| ID | Main ID | Finding | Location | Fix |
|---|---|---|---|---|
| L1 | L1 | The JWT cannot be revoked: logout only deletes the cookie, a password change keeps 24h tokens valid, and `accessToken` is returned to JavaScript, which defeats HttpOnly | `routes/auth.py:124,129-133,183`; `config.py:28` | Add a `session_epoch` claim checked against the user row; drop `accessToken` from the browser login response |
| L2 | L4 | HMAC v1 is still accepted (no method/path binding, no replay check) when version and nonce headers are absent | `common/auth.py:172-178`; `internal.py:49` | Reject v1 |
| L3 | L5 | Token type confusion: `verify_session_token` ignores `typ`. When `internal_auth_secret` is empty, callback tokens (no `ns`) are signed with the session secret and accepted on `/ws/{provider}` with `*` scope. WS tokens are also reusable on `/ws/{provider}` because the `jti` is not consumed there | `common/auth.py:60-75`; `public.py:165-174,318` | Check `typ`; always use separate keys; consume the `jti` |
| L4 | L6 | The operator trusts pod labels, not ownerReferences, so any labelled pod in the namespace becomes WARM and receives activate payloads | `operator/reconciler.py:42-75`; `main.py:100-152` | Require `ownerReferences.uid == CR uid` |
| L5 | L7 | OAuth re-link by email: an existing oauth2 row is matched on email with a *different* subject, and the subject is overwritten. If the identity provider lets an email be reassigned (e.g. on GitHub), this is an account takeover | `db.py:297-306,331-332` | Match on `(issuer, subject)` only |
| L6 | L8 | Pod logs are not restricted to managed agent pods, so a viewer can read any pod in an accessible namespace | `k8s_client.py:416-445`; `private.py:393-415` | Check the `managed-by` label before reading logs |
| L7 | L9 | Public callers control `sipDomain`, `sipPassword`, `sipDialoutUri`, `moqRelayUrl` and `moqVerifySsl` per session, which can redirect bot media or SIP dial-out. Toll fraud is possible if bots dial through an org trunk; the runner side was not verified | `public.py:512-590` | Allowlist these per agent spec; make them non-overridable by default |
| L8 | L10 | CLI: Rich markup and escape injection from pod logs and audit rows; secrets on argv; `keys create` defaults to `*` | `cli/main.py:258,305-340,440,604-611` | `markup=False` plus escaping; read secrets from stdin; default to the current namespace |
| L9 | L11 | Kind `extraPortMappings` binds 0.0.0.0, exposing the dev stack (with `admin123`) to the LAN. Kind rated the combination with C2 Critical if reachable from an untrusted network | `deploy/kind/kind-config.yaml:5-17` | `listenAddress: 127.0.0.1` |
| L10 | L12 | Dashboard build: `npm ci \|\| npm install` fallback; no `.dockerignore`, so the host's `node_modules` overwrites the lockfile install | `dashboard/Dockerfile:5-6` | Use plain `npm ci`; add a `.dockerignore` |
| L11 | L13 | Plain env values: TURN credentials in `PIPECAT_ICE_SERVERS_JSON`, LiveKit key; custom ServiceAccounts use a substring blocklist | `templates/gateway.yaml:159,173-177`; `pod_builder.py:33,186-192` | Use `secretKeyRef`; use a ServiceAccount allowlist |
| L12 | L14 | The dashboard still reads a Bearer key from `localStorage`; the UI permission default for an unknown role is `system_admin` (UI only; the server enforces roles) | `dashboard/src/api/client.ts:343-350`; `auth/permissions.ts:22` | Remove the read path; default to `viewer` |

**Hardening nits** (Main):
- `readOnlyRootFilesystem` is missing on the gateway, operator and redis.
- Images are not pinned by digest; first-party images use the `tag: dev`.
- `.venv` is writable by the app user in runtime images.
- LiveKit `enableLoopbackCandidate: true` is the default.
- Minimum password length is 6 (`models.py:247,257`).
- `examples/livekit-agent/bot.py:406` logs caller text (PII) at INFO.

---

## Live results on the kind cluster (`kind-pipecat-k8s`, 2026-11-24)

**Deployment:**
- Helm release `pipecat`, revision 13, namespace `pipecat-system`, running `:dev` images.
- Kubernetes v1.37.0, one node, five application Deployments with ready endpoints, and two example agent Pods in `pipecat-agents`.
- The only user-supplied value is `networkPolicy.allowedEgressCidrs: [172.20.0.0/16]`; everything else is a chart default.
- Kind matched 17 installed gateway modules and 2 operator modules to `db5d861` by SHA-256. Where Kind lists something as code-confirmed, it relies on that match.

**How each review probed it:**
- **Main** probed from the host through `localhost:8000` (dashboard NodePort) and `localhost:7880` (LiveKit). It used `kubectl exec` into an agent pod to act as tenant code. It logged in with the default password and used the published signing keys.
- **Kind** was read-only. It made no changes, did not try the default password, did not use signing keys, started no calls and tested no route from a tenant pod. It compared Secret values against the chart defaults in memory and reported only whether they matched.

**State changes** (all made by Main):
- One smallwebrtc session was started and then stopped (`e5c90408-…`, now `cancelled`). The pool recycled that pod as usual.
- One failed login was made as `security-review-probe@example.invalid`. It is now an audit-log entry and cannot be removed.
- Nothing else was created or modified.
- The local cookie jar holding the admin JWT has been deleted.

| Finding | Live result | Evidence (source) |
|---|---|---|
| C2: default credentials | **Confirmed** | **Main:** `POST /auth/login` with `admin@pipecat.local`/`admin123` returned 200 and `system_admin`. In `pipecat-secrets`, every one of `adminPassword`, `jwtSecret`, `sessionTokenSecret`, `internalAuthSecret`, `livekitApiSecret` and `redisPassword` still holds its public default. **Kind:** independently matched the running JWT, session-token, internal HMAC and LiveKit secrets, the mounted LiveKit config Secret, the bootstrap password env var and the Redis password to the chart defaults. |
| C2: forged session token, no account | **Confirmed** (Main) | `/ws/twilio?agent=X` rejected requests with no token or a garbage token (HTTP 403). A token minted offline with the public `dev-insecure-session-secret…` passed authentication and reached the agent lookup (`close 1011 "Agent … not found"`). With the real `example-livekit-agent` name, which has all 7 telephony providers enabled, this would start sessions without authentication. That step was not run, to avoid claiming pods. |
| C2: public LiveKit dev secret | **Confirmed** (Main) | A JWT signed with `secret-dev-livekit-key-at-least-32-chars` called `RoomService/ListRooms` on `localhost:7880` and got 200. The same key can mint `roomJoin`/`roomRecord` grants for any live call. |
| C1: master HMAC secret in tenant pods | **Confirmed** | **Main:** the agent pod spec contains a literal `PIPECAT_INTERNAL_AUTH_SECRET`. From inside the pod, an unsigned `POST /internal/sessions/<id>/complete` got 401; the same request signed with the env secret got **200** (`{"recorded":false}`, because the session ID was fake). With a real session ID this completes another tenant's session. **Kind:** both running agent Pod specs hold a non-empty literal identical to the gateway's key; the agent egress policy explicitly allows gateway traffic. |
| C3: session proxy serves pod HTML on the dashboard origin | **Confirmed** (Main) | With the dashboard cookie only, `GET /v1/public/example-livekit-agent/sessions/<sid>/docs` returned `200 text/html` (the runner's FastAPI Swagger UI) with no CSP. This works even with the stock runner image. That page loads unpinned `https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/...` into the dashboard origin, so a third-party CDN also becomes an XSS vector. Kind confirmed the same proxy code is deployed. |
| H2: gateway and operator RBAC | **Confirmed** | **Main:** `kubectl auth can-i --as=…:pipecat-gateway` returned `yes` for `create secrets`, `list secrets`, `patch pods`, `update configmaps` and `create pipecatagents` in `kube-system`. The operator can `create pods -n kube-system`. **Kind:** the live ClusterRoleBindings match, and both services have API tokens mounted. |
| H10: plaintext HTTP, non-Secure cookie | **Confirmed** (Kind) | The dashboard answers over HTTP, the gateway's public URL is HTTP, and the gateway Deployment sets the cookie Secure flag to false. |
| H11: ephemeral database | **Confirmed** (Kind) | The gateway's SQLite file is under container `/tmp`; the Pod has only a projected volume; there are no PVCs in the cluster. |
| M2: no quotas | **Confirmed** (Kind) | Neither application namespace has a ResourceQuota or LimitRange; LiveKit has no container resource limits. |
| M3: runner unauthenticated | **Confirmed** (Main) | Runner `GET /status` answers without credentials. Cross-pod access was blocked by NetworkPolicy here, so only same-pod or gateway-path access was observed. |
| M4: NetworkPolicy | **Partly mitigated here** | **Kind:** both isolation NetworkPolicies exist, and kindnet's nftables table is active (3 hooked chains, 22 rules). **Main**, from inside the agent pod: blocked to other agent pods, Redis, the operator, the dashboard pod, IMDS and the NodePort. **Open:** the gateway Service (all ports, including `/internal`), the LiveKit Service, the internet, **TCP/53 to arbitrary IPs (8.8.8.8)**, the **kube-apiserver** (`10.96.0.1:443`; anonymous `/version` returns 200, secrets return 403) and the **kubelet `172.20.0.2:10250`** (401). The apiserver and kubelet are reachable because of the `172.20.0.0/16` bridge exception. |
| M6: public `/metrics` | **Confirmed** | **Main:** `GET /metrics` without credentials returns per-agent session counters. **Kind:** credential-free `GET /metrics` returned 200 with Prometheus text, while `GET /v1/agents` returned 401. |
| M7: XFF spoofing | **Confirmed** (Main) | A failed login sent with `X-Forwarded-For: 6.6.6.6` was audited with `ipAddress: 6.6.6.6`. Rotating the value bypasses the per-IP login limit. |
| M9: headers | **Confirmed** | **Main:** `GET /` (SPA HTML) carries only `Server: nginx/1.30.8`: no `X-Frame-Options`, `nosniff` or CSP. API locations do carry XFO/nosniff. **Kind:** same result; the health endpoint has frame and nosniff headers, the root does not. |
| L1: JWT survives logout | **Confirmed** (Main) | After `POST /auth/logout`, the same JWT still returns 200 on `/auth/me`. |
| L9: host exposure | **Confirmed** | **Main:** kind publishes `0.0.0.0:8000`, `:7880` and `:7881` on the WSL interface (`172.24.161.206`). This is reachable from the Windows host, and from the LAN if WSL is in mirrored or bridged networking mode. **Kind:** Docker binds those ports to all IPv4 interfaces; the Kubernetes API mapping is loopback-only. Off-host firewall reachability was not tested. |
| H1: Daily key exfiltration | Not exploitable here | `dailyApiKey` is empty (Main, Kind). The code path is unchanged. |
| H3: OAuth open registration | Not applicable here | OAuth is disabled (`/auth/config`; Main, Kind). |
| H4: auth-mode typo | Not applicable here | **Kind:** the live public config reports enforced authentication, and an anonymous management request was denied. The risk depends on a configuration change. |
| H5: recording ownership | Not demonstrated | **Kind:** the deployed code merges runner metrics into session metadata and uses the stored room name for lifecycle operations. No LiveKit Egress Deployment was present, so recording another room was not tested. |
| H6: stale completion | Prerequisite absent | **Kind:** the only agent uses `Never` reuse, not `Cooldown`. |

### Immediate actions for the kind cluster

Do these even on a dev box, since the ports are bound to 0.0.0.0:
1. Bind the kind port mappings to `127.0.0.1`, or firewall them (L9).
2. Change the admin password in the account store, **and** change the Helm `adminPassword`. Because the database is in `/tmp` (H11), a gateway restart recreates the admin from the Helm value.
3. Rotate all secrets: run `helm upgrade` with independent random values, then restart the gateway, operator and LiveKit. Replace agent pods that still hold old values, and invalidate outstanding sessions. **Restarting the gateway wipes its SQLite database (H11):** all users, API keys, projects and the audit log are lost, and the admin is recreated from the Helm value. Export anything you need first.
4. Narrow `allowedEgressCidrs` from `172.20.0.0/16` to the specific hosts and ports actually needed (M4).
5. Note that rotation does not fix C1: new agent pods receive the new internal key. That needs the protocol change.

---

## Verified as sound

From Main's source review, unless noted. **Caveats** point to findings that limit a claim.

- **API keys:** 192-bit random, stored as SHA-256 and compared in constant time.
- **Passwords:** scrypt.
- **Session JWT:** HS256 is pinned; role and `is_active` are re-read from the database on every request. (Revocation is still missing; see L1.)
- **OAuth:** PKCE, plus a state bound to a cookie and consumed single-use from Redis (`getdel`). It requires a verified email, does not auto-link to local accounts, and redirects to a fixed `/` (no open redirect). (*Caveat:* see L5 on re-linking by email, and H3.)
- **Users and API keys:** role ceiling and namespace-subset checks on create, update and delete in the native routes. (*Caveat:* the PCC-compat route can issue a `*` key for the default org; see H8.)
- **Reserved namespaces:** checked on every workload and secret route. (*Caveat:* the reserved list is a denylist (M1), and the compat API accepts unregistered namespaces (M12).)
- **Secrets:** write and delete refuse unmanaged Secrets.
- **Session proxy (request side):** strips `Cookie`, `Authorization` and internal headers, rejects `..`, and blocks runner control paths. (The response side is C3.)
- **WebSocket session tokens:** single-use via `jti` setnx, and bound to agent and namespace. (*Caveat:* not on `/ws/{provider}`; see L3.)
- **SPA static handler:** path traversal is fixed (`main.py:171-180`).
- **CORS:** never a wildcard when credentials are allowed.
- **Dashboard:** no `dangerouslySetInnerHTML`, `eval` or HTML sinks; React 19 blocks `javascript:` hrefs.
- **Agent pods:** no SA token automount; `runAsNonRoot` and `seccompProfile: RuntimeDefault`; `allowPrivilegeEscalation: false`; all capabilities dropped. No hostNetwork, hostPath or privileged containers anywhere. **Kind confirmed this live** for every inspected application container. The agents, dashboard, Redis and LiveKit have no mounted SA token; the gateway and operator do (see H2).
- **First-party images:** run as UID 10001.
  - `livekit-egress` sets no `runAsUser`, and its upstream image may run as root.
- **Pod claiming:** atomic, through a Redis Lua script (`state.py` `CLAIM_WARM_POD_LUA`), so one pod cannot be claimed twice. (*Caveat:* the **release** path does not check ownership; see H6.)
- **Telephony TwiML/XML responses:** HTML-escaped (`transports/websocket.py:195-217`).
- **Telephony handshake:** capped at 10 frames of 64 KiB and a 10-second timeout.
- **Namespace from caller-controlled `call_data`:** checked against the credential's allowed and token namespaces (`public.py:853-869`).

---

## Tests and dependency scans

| Check | Result | Source |
|---|---|---|
| Repository tests | All 69 passed | Codex |
| `helm lint` | Passed | Codex |
| Helm render with `productionGuard=true` + `existingSecret` | Succeeded, keeping the published LiveKit secret (C2) | Main, Codex |
| Dashboard npm lockfile audit | 0 known vulnerabilities | Codex |
| Python advisories, local dev environment | 111 distributions; 6 advisory IDs, all for the local `pip 25.0.1` (a local tool, not shipped) | Codex |
| Python advisories, running containers | Gateway (47 packages), operator (31) and one example agent (103; both agent Pods share the image digest): 0 advisories, 0 skipped. Project-local packages excluded | Kind |

Main ran no `npm audit` and no Python CVE scan.

**Limits:** production Python images resolve dependencies at build time (`packages/gateway/Dockerfile:14`), so the local scan cannot show what a newly built image contains. The container scan covers Python packages only, not OS libraries, native binaries or whole images.

## What was not covered

- **Source not read in depth** (Main):
  - `provider_registry.py` / `providers_catalog.json`
  - the Daily and SmallWebRTC transport internals beyond their outbound calls
  - Alembic migrations
  - test code
- **Secrets scan:** a tracked-file scan (`git ls-files`) found no `.env`, key or DB files; `*.db` is gitignored (Main).
- **Live exploitation:** limited to the probes listed above. No end-to-end attack was run against another tenant's real session.
- **Not verified on any cluster** (Codex, Kind):
  - admission policies on a production cluster;
  - NetworkPolicy enforcement on CNIs other than kindnet;
  - ingress reachability and off-host firewall reachability;
  - end-to-end packet enforcement;
  - the contents of production-built images;
  - that credential rotation actually takes effect.

---

## Suggested fix order

1. **C3:** make the session proxy Bearer-only, sanitize its responses, and disable the runner's `/docs`.
2. **C1, H5 and H6:** all three are in the completion path (`internal.py`). Stop shipping the master HMAC key to pods. Require the session token on completion. Move runner metrics into a typed field. Make release idempotent and check ownership.
3. **H1 and H4:** remove the Daily key fallback, and validate `auth_mode` strictly. Both are small changes.
4. **C2, H3 and H10:** secure defaults, a startup guard, guards that hold when `existingSecret` is set, closed OAuth registration, Secure cookies and TLS.
5. **H2, H7, H8, M1 and M8:** per-namespace RBAC, a namespace allowlist, fail-closed NetworkPolicy, quota and Pod Security provisioning, and no implicit `*` scope on any credential.
6. **H9 and M4:** pin resolved IPs in the SSRF guard, and add gateway egress policy.
7. **H11:** durable database storage and an independent audit sink.
8. **M2–M13:** in any order. M6, M9, M10 and M13 are small, self-contained changes.
9. **L1–L12** and the hardening nits.
