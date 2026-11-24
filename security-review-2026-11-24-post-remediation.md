# Security Review: pipecat-kubernetes, post-remediation (2026-11-24)

**Baseline:** `8b8928c`. The review started on `b3141bc` with a dirty tree; those changes were committed as `8b8928c` while it ran. That commit touches only dashboard files and adds the `cryptography` dependency to the gateway, so gateway line numbers are the same in both.

**Scope:** this review follows `security-review-2026-11-24-combined.md` and does three things.

1. Reviews the code that no earlier review has seen: commits `765abc4` (SAML 2.0, SCIM 2.0, revision history, rollback, canary, org quotas) and `b3141bc` (session timeline).
2. Audits whether commit `9867b4f` actually fixed each finding of the combined review, and whether the two later commits undid any fix.
3. Narrows the gaps the combined review declared: the Daily, LiveKit and SmallWebRTC provisioning code, provider model discovery, and dependency and secret scans. What is still unread is listed under *What was not covered*.

**Threat model** (unchanged from the combined review): an unauthenticated internet user; a tenant user (`viewer`, `operator` or `admin` scoped to namespaces, where an `operator` runs their own code in agent pods by design); a compromised agent pod; a compromised gateway. The goal is to keep tenants isolated from each other and from the control plane.

**Evidence labels.** Each finding says how it was established:

- **Confirmed by test:** reproduced against an in-memory gateway (`create_gateway_app` with fakeredis and SQLite, the same harness the repository's integration tests use) or by calling the function directly. These tests touched no cluster and made no network requests.
- **Confirmed by reading:** the full path from entry point to sink was read in the current tree.
- **Suspected:** plausible from the code, not fully traced.

No code was changed and nothing was committed. Outside the tests, the only external requests were the dependency scans (package names and versions sent to the npm and PyPI advisory services), one library-documentation lookup, and one fetch of a Microsoft documentation page. One reviewer ran a read-only `docker ps`.

---

## Verdict

**The earlier review's findings are fixed in substance.** Of the 39 numbered findings, none is fully open, and the two later feature commits removed no control. All three Criticals and 9 of the 11 Highs are fixed. Eight findings are partly fixed, all with Low or Medium residuals (section F). For two of them (M1, H7) the gap grew: `765abc4` added canary, rollback and promote routes that write agent specs without the checks the fix introduced (B1).

**The new enterprise code is where the risk now sits.** The identity lifecycle does not hold: SCIM deactivation can be silently ignored (A1), API keys outlive the user who made them (A2), and a namespace admin can put a local password on an SSO account (D1). SAML should not be enabled yet (A3, A4).

**Recommendation:** do not use this build for a shared production rollout until A1, A2, D1 and B1 are fixed and the image namespace in E1 is confirmed. Leave SAML disabled until A3 and A4 are addressed.

## Summary

| ID | Severity | Finding | Evidence |
|---|---|---|---|
| A1 | **High** | SCIM deprovisioning is ignored when `active` arrives as the string `"False"`, which Microsoft documents Entra ID as sending | test; vendor doc |
| A2 | **High** | Deactivating or deleting a user does not revoke the API keys they created | test |
| E1 | **High** if the registry namespace is not yours, else Low | First-party images default to unqualified `pipecat-k8s/*:dev` on Docker Hub | render; ownership not checked |
| A3 | Medium | SAML accepts unsolicited responses and is not bound to the browser (login CSRF) | test |
| A4 | Medium | Hand-written XML signature verifier rejects spec-conformant signatures; SHA-1 accepted; DTD filter bypassable | test |
| B1 | Medium | Secret-type, quota and isolation checks exist only on `POST /v1/agents`; canary, rollback and the compat deploy route skip them | test |
| C1 | Medium | Call transcripts and tool payloads are stored with no retention and are readable by viewers | reading |
| C4 | Medium (conditional) | LiveKit room names can collide across tenants whose namespace names share a prefix | reading |
| D1 | Medium | A namespace `admin` can set a local password on an SSO account and sign in as that user | test |
| D2 | Medium | No origin check on cookie-authenticated requests; CSRF protection rests on `SameSite=Lax` and a framework default | test |
| E2 | Medium | `productionGuard` and the startup check accept weak static API keys and `auth.mode=optional` | render, reading |
| E3 | Medium | Rendering without cluster access opens gateway and operator egress on 443/6443 and regenerates secrets on every render | render |
| E4 | Medium (after gateway compromise) | One admission policy guards cluster-wide Secrets; the gateway can remove tenant network isolation | reading, render |
| E5 | Medium | Behind an Ingress or HTTPRoute all clients share one login rate-limit bucket | reading, render |
| E6 | Medium | Tenant resource controls miss GPUs, ephemeral storage and agent object counts | reading |
| A5, A6 | Low | SCIM tokens are cluster-wide; namespace scope fails open on bad data | reading |
| B2, B3 | Low | Quotas are not atomic and the canary header is caller-controlled; revision history exposes old `env` values to viewers | reading |
| C2, C3 | Low | Telephony secret is cluster-wide on the webhook route; smaller session-start issues | test, reading |
| D3, D4 | Low | Unpinned dependencies; smaller dashboard and CLI issues | reading, tools |
| E7, E8 | Low | Unrestricted public egress ports from agent pods; other chart items | render, reading |

---

## A. Identity and provisioning (new in `765abc4`)

### A1 (High). SCIM deprovisioning is silently ignored when `active` arrives as a string

*Confirmed by test.* `packages/gateway/pipecat_k8s_gateway/routes/scim.py:362, 419, 490, 505`

Every place that reads `active` uses Python truthiness: `bool(val)`, `bool(val["active"])`, `bool(body.get("active", ...))`. The string `"False"` is truthy, so a deactivation request sets the user **active**.

Microsoft's page *Known issues with SCIM 2.0 protocol compliance* (Microsoft Learn, updated 2026-02) shows the disable-user request for non-gallery apps as `"op": "Replace", "path": "active", "value": "False"`. The boolean form is sent only when the tenant URL carries the `aadOptscim062020` flag. The page says the compliant form will become the default later, without a date, so check what your tenant sends. Entra is one of the three identity providers the module names as its targets.

Reproduction: `PATCH /scim/v2/Users/{id}` with `{"Operations":[{"op":"Replace","path":"active","value":"False"}]}` returned `200` with `"active": true`, and the user's dashboard session kept working. The identity provider sees a success response, so nothing signals that the offboarding failed.

**Impact:** a terminated user keeps their role. For an `operator` that includes deploying code into tenant namespaces.

**Fix:** parse `active` strictly. Accept booleans and the case-insensitive strings `true`/`false`; return `400 invalidValue` for anything else. Add a test that uses the Entra payload shape.

### A2 (High). Deactivating or deleting a user does not revoke the API keys they created

*Confirmed by test.* `db.py:493-500` (`delete_user`), `db.py:543-564` (`verify_api_key`), `db.py:1586-1609` (`ApiKeyRow`)

An API key is an independent credential. Its row stores `created_by` as a free-text email and has no link to a user row. `verify_api_key` checks only revocation, type and expiry. Nothing in `delete_user`, `update_user`, `update_scim_user` or the SCIM routes touches keys.

Reproduction: an `operator` created a key, was deactivated through SCIM (the cookie session correctly returned `401`), then deleted through SCIM. The key passed authentication on `/v1/public/{agent}/start` after both steps. Keys have no expiry unless the creator chose one.

This is rated High on the assumption that a key should not outlive its creator's access. If keys are meant to be organization-owned service credentials, the design still needs an owner field and an offboarding step, because today nothing prompts an administrator to review them.

**Impact:** offboarding through SCIM, SAML or the admin UI does not remove access for anyone who minted a key first. A private (`sk_`) key carries its role and namespace scope into the management API. Role or namespace reductions on the user are also not reflected in keys they already hold.

**Fix:** store the creating user's ID on the key. On deactivate, delete, or role or namespace reduction, revoke or re-scope that user's keys. At verification time, reject a key whose owner is missing or inactive. Consider a default maximum key lifetime.

### A3 (Medium). The SAML endpoint accepts unsolicited responses and does not bind the response to the browser

*Confirmed by test.* `saml.py:443-447, 483-490, 500-513`; `routes/auth.py:328-411`

`InResponseTo`, `Destination`, `Recipient` and `SubjectConfirmationData` are each checked only if present. A response with none of them, sent without any prior `/auth/saml/login`, was accepted. When `InResponseTo` is present, it is matched against a Redis key that any visitor can create, not against a value held by this browser. OAuth, by contrast, binds its state to a cookie (`routes/auth.py:229-237`).

**Impact:**
- **Login CSRF.** Any user of the identity provider can capture their own valid response and auto-submit it from a page the victim visits. The victim's browser is then signed in to the attacker's account. Anything the victim enters afterwards (provider API keys on the Secrets page, bot code) lands in the attacker's namespace.
- IdP-initiated sign-on cannot be turned off.
- A stolen assertion is replayable until its `NotOnOrAfter` if it has not been used yet. The single-use check only protects after first use.

**Fix:** require `InResponseTo` by default and bind it to a cookie set at `/auth/saml/login`, as the OAuth flow does. Make IdP-initiated sign-on an explicit opt-in setting. Require `Destination` or `Recipient` to be present and equal to the ACS URL.

### A4 (Medium). The XML signature verifier is hand-written and rejects spec-conformant signatures

*Confirmed by test with hand-built exclusive-C14N documents; not tested against a live identity provider.* `saml.py:145-244`

The verifier ignores the `CanonicalizationMethod` and `Transforms` the document declares. It re-serializes each element with `ElementTree` and applies C14N 2.0. `ElementTree` discards the original namespace prefixes, so the bytes that are hashed start with `<ns0:SignedInfo xmlns:ns0=...>`. An identity provider signs the exclusive-C14N form with its own prefixes (`ds:`, `dsig:`, or a default namespace). Those bytes differ, so the RSA check fails.

Evidence:
- I built two minimal responses whose digest and signature are computed over the exclusive-C14N bytes, as the specification requires. With Okta-style prefixes (`saml2:`, `ds:`) the verifier returned `SAML XML digest verification failed`. With Keycloak-style prefixes (`saml:`, `dsig:`) it returned `Invalid SAML XML signature`.
- A document signed by the module's own signer still verified after its prefixes were renamed, which shows the hash is taken over the rewritten form.
- The repository's tests sign with `sign_saml_element` from the same module, so they cannot detect this.

Wrapping resistance itself looks sound: the element that is verified is the element whose attributes are read, extra `ds:Signature` children are not consumed, and comments inside `NameID` cannot truncate the value.

**Impact:** this fails closed, so it is not exploitable today. The risk is what follows: SAML login will not work against Okta, Entra or Keycloak, and whoever fixes that will be editing signature-verification code under pressure. Two further weaknesses are in the same file:
- SHA-1 digests and RSA-SHA1 signatures are accepted (`saml.py:49, 56`).
- The DTD filter is a byte regex (`saml.py:43, 135`). A UTF-16 document with a `DOCTYPE` passed it, and its internal entity was expanded. The endpoint is unauthenticated. The installed expat (2.6.3) limits entity amplification and Python does not load external entities, so the impact is bounded.

**Fix:** replace the verifier with a maintained library (`signxml`, or `python3-saml` on `xmlsec`), configured with the pinned certificate, SHA-256 or better only, and exactly one expected reference. Add a fixture captured from a real identity provider. Parse with `defusedxml`.

### A5 (Low). SCIM tokens are cluster-wide and can rewrite accounts they did not create

*Confirmed by reading.* `routes/scim.py:54-88, 391-444, 447-550`; `db.py:1218-1254`

- One SCIM token can set any non-`system_admin` user, including local password accounts, to `admin` on any list of namespaces, change their email, or deactivate them. There is no per-organization token. Treat the token as a cluster user-administrator credential.
- `entitlements` values are not checked against registered projects or the reserved list (`routes/scim.py:170-180`). Use-time checks still block reserved namespaces.
- Authentication failures are not rate limited or audited. `request.json()` has no size limit, and a non-object body raises a 500.
- `scim_enabled` defaults to `true` (`config.py:118`), so the endpoints are exposed on every install. They are inert until a token exists.

**Fix:** default `scim_enabled` to `false`. Restrict SCIM writes to accounts whose `auth_provider` is `scim` or `saml`. Validate entitlements with the same function the admin API uses (`resolve_and_validate_namespaces`). Rate limit and audit failed token attempts.

### A6 (Low). Namespace scope fails open on empty or malformed data

*Confirmed by reading.* `db.py:362, 523, 1557, 1564-1569, 1595, 1604-1609`

`UserRow.parsed_namespaces()` and `ApiKeyRow.parsed_namespaces()` return `["*"]` when the stored JSON is empty, malformed or not a list. `create_user` and `create_api_key` store `["*"]` when given an empty list. The column default is also `["*"]`. Every current caller passes a non-empty list, so this is latent, but the earlier H8 (a compat route silently issuing `*`) had the same root cause.

**Fix:** return `[]` on empty or bad data, require an explicit list in the two create functions, and change the column default to `[]`.

---

## B. Deploy path (new in `765abc4`)

### B1 (Medium). Deploy-time checks exist in one route only; canary and the Pipecat-Cloud-compatible route skip them

*Confirmed by test (gateway side).* `routes/private.py:212-281` (checks), `routes/private.py:625-760` (canary), `routes/private.py:487-534` (rollback), `routes/pcc_compat.py:408-422`

`POST /v1/agents` enforces four things before writing the custom resource: the `maxAgents` org quota, that `secretRefs` name only `Opaque` Secrets (the fix for M1), that the code ConfigMap is the managed one (M2), and that tenant isolation is in place (H7). The other writers call `k8s.upsert_agent` directly.

| Path | Secret type | `maxAgents` quota | Isolation check | Revision recorded |
|---|---|---|---|---|
| `POST /v1/agents` (stable fields) | yes | yes | yes | yes |
| `POST /v1/agents` with `spec.canary.secretRefs` | **no** | yes | yes | yes |
| `PUT /v1/agents/{name}/canary` with `spec` | **no** | n/a | **no** | yes |
| Rollback or canary from a stored revision | **no** (replays the stored spec) | n/a | **no** | yes |
| `POST/PUT /v1/organizations/{org}/services` | **no** | **no** | **no** | **no** |

Reproduction: `POST /v1/agents` with a `kubernetes.io/dockerconfigjson` Secret in `secretRefs` returned `400`. The same Secret was accepted by `PUT .../canary` (weight 100), by `spec.canary.secretRefs`, and by the compat route. With `maxAgents: 3` and three agents, the native route returned `429` and the compat route created a fourth.

The operator re-validates the ConfigMap name and refuses to create pods in a namespace without the isolation NetworkPolicy (`operator/main.py:201`, `pod_builder.py:52-81`), so M2 and H7 hold on these paths. It does not check Secret types.

**Impact:** an `operator` can mount non-Opaque Secrets from a namespace they deploy to into code they control, through `envFrom`. That exposes registry pull credentials (including the platform's `global.imagePullSecrets` Secret, which must exist in every tenant namespace when it is set) and TLS keys, which the Secrets API otherwise hides. One caveat I did not verify: whether keys that are not C identifiers, such as `.dockerconfigjson` and `tls.key`, are injected by `envFrom` depends on the cluster's environment-variable name validation, which newer Kubernetes releases relax. Keys that are valid identifiers, such as `token` in a service-account token Secret, are injected on any version. The `maxAgents` quota is not a control for anyone with compat-route access.

**Fix:** move the checks into one function that every writer calls (or into `k8s.upsert_agent`), and apply the Secret-type check to `canary.secretRefs` and `canary.imagePullSecrets`. Add the Secret-type check to the operator as well, since the custom resource is the real trust boundary. Re-validate a stored spec before a rollback applies it.

### B2 (Low). Quota enforcement is not atomic, and callers can choose the canary track

*Confirmed by reading.* `routes/public.py:326-411, 415-432, 447`; `db.py:1048-1088`

- Session quotas are checked at the start of `_start_agent_session`, and the session row is written only after the pod is claimed and activated. Parallel requests all pass the check. The overshoot is bounded by the per-caller rate limit and the agent's `maxAgents`.
- `compute_org_usage` loads every session row for the month on every session start.
- Any caller with a public key can send `X-Pipecat-Canary: always` or `never` and override the configured traffic split. If the canary header is meant for operators, it should require that role.
- Each rejected start emits a `quota.exceeded` webhook.

**Fix:** reserve quota with an atomic Redis counter before claiming a pod, and release it on failure. Aggregate usage in SQL. Gate the canary header on role, or document it as public.

### B3 (Low). Revision history keeps old environment values and is readable by viewers

*Confirmed by reading.* `routes/private.py:434-483`; `db.py:1765-1790`

Each revision row stores the full spec, including `env` values, until the agent is deleted. `GET /v1/agents/{name}/revisions` requires only `viewer` and returns it. A secret that was once placed in `env` and later moved to a Secret stays readable. The same request also writes a row when the history is empty, so a read-only role causes a write. Bot source is not returned (`hasBotCode` only).

**Fix:** redact `env` values for roles below `operator`, and seed the baseline revision from a write path.

---

## C. Sessions, telephony and timeline

### C1 (Medium). Call transcripts and tool payloads are stored indefinitely and are readable by viewers

*Confirmed by reading.* `runner/timeline.py:216-225, 285, 316, 361-409`; `db.py:1320-1372`; `routes/private.py:1100-1110`

The timeline observer captures user and bot transcripts, tool-call arguments and tool results by default (`capture_transcripts=True`, `capture_tool_payloads=True`). The gateway stores up to 2,000 events per session, each with up to 8 KiB of text and 16 KiB of payload. There is no retention period, no purge job and no delete route for sessions or events. Any `viewer` in the namespace can read them. The module docstring of `db.py` still says the ledger holds "metadata only, zero raw audio/PII".

**Impact:** this is a data-protection exposure, not a break of tenant isolation. Voice transcripts routinely contain personal, health or payment data, and tool arguments can contain credentials. The data also flows into database backups.

**Fix:** make transcript and payload capture opt-in per agent, add a retention setting with a purge task, require `operator` to read transcript text, and correct the docstring. Stop accepting events once a session is finished: the callback token stays valid for the session's maximum duration plus ten minutes (`routes/public.py:520-527`, `routes/internal.py:69-81`).

### C2 (Low). The telephony shared secret is cluster-wide on the webhook route

*Confirmed by test.* `routes/public.py:1213-1223`

The fix for M8 scopes the telephony secret to `PIPECAT_STATIC_KEY_NAMESPACES` on the WebSocket route (`routes/public.py:166-171`). The webhook route sets `principal = None` when the secret matches and then skips the namespace check. It mints a session token for whatever organization is in the URL.

Reproduction: with the default scope (`pipecat-agents` only), `POST /v1/public/webhooks/pipecat-sales/s1/twilio?token=<secret>` returned `200` with a token for `pipecat-sales`.

**Fix:** apply the static-key namespace scope in `_handle_telephony_webhook` too.

### C3 (Low). Smaller session-start issues

*Confirmed by reading.* `routes/public.py`

- `moqNamespace` is taken from the caller without a namespace prefix and is not gated by `allowSessionOverrides` (`:817`). On a shared relay, a caller who knows another session's namespace string could join it.
- `sipUser` and `sipTransport` are caller-controlled regardless of `allowSessionOverrides` (`:762-773`).
- `dailyRoomProperties` from the caller is passed to the Daily API under the platform key (`:691-695`).
- Request bodies on the session proxy and on timeline ingest are read without a size limit (`:1017`, `routes/internal.py:51`).
- A caller's `iceServers` list replaces the agent's ICE configuration for both the client and the pod, with no opt-in on the agent (`transports/smallwebrtc.py:318-327`). The caller decides which STUN and TURN servers the bot contacts for that session. The egress policy keeps private addresses out of reach.

### C4 (Medium, conditional). LiveKit room names can collide across tenants whose namespace names share a prefix

*Confirmed by reading; not exercised against a LiveKit server.* `routes/public.py:557-581, 636-648`; `transports/livekit.py:137-161`; `session_lifecycle.py:138-140`

A caller may choose `livekitRoomName`. The gateway scopes it with `raw_room if raw_room.startswith(f"{ns}-") else f"{ns}-{raw_room}"`. Namespace names can contain hyphens, so the prefix is ambiguous: a caller in namespace `acme` who asks for room `acme-prod-support` gets the same room as a caller in namespace `acme-prod` who asks for `support`. Both are on the shared LiveKit server.

The room lock prevents two live sessions in one room. It does not prevent this sequence:
1. A caller with a public key for `acme` starts a session in `acme-prod-support`. The response includes a LiveKit token that grants `roomJoin` for that room name, valid for the session's maximum duration plus five minutes (up to about four hours).
2. The caller ends the session. The lock is released; the token stays valid.
3. When `acme-prod` later starts a call in `support`, the caller joins the room with the retained token and hears the call.

While the first session is open, the lock also blocks the other tenant from using that room name.

**Preconditions:** two registered namespaces where one name is a hyphen-prefix of the other, and a victim who uses explicit, predictable room names. Auto-generated room names include part of the session UUID and are not guessable.

**Fix:** always add the prefix, never accept a caller-supplied one, and use a separator that cannot occur in a namespace name (for example `_`). Issue room tokens that expire with the session.

---

## D. Dashboard, CLI and supply chain

The dashboard has no HTML-injection sink: no `dangerouslySetInnerHTML`, no `innerHTML` with data, no `eval`, no iframes, no markdown or SVG rendering of tenant data. Tenant-controlled strings (agent names, pod logs, timeline text, audit rows) render as text. There is no XSS finding.

### D1 (Medium). A namespace `admin` can set a local password on an SSO account and sign in as that user

*Confirmed by test.* `routes/auth.py:531-565` (no `auth_provider` check), `db.py:487-488`, `routes/auth.py:111-112` (login by email only), `dashboard/src/pages/Users.tsx:864-876`

`PATCH /v1/admin/users/{id}` accepts `password` for any user the caller may manage, whatever their provider. `/auth/login` then accepts that password, because it looks the user up by email and never checks `auth_provider`.

Reproduction: an `admin` scoped to one namespace set a password on a SAML-provisioned `operator` (`200`, `authProvider: saml`), and a local login with that email and password returned `200`.

**Impact:** there is no scope escalation, because the target must have a role and namespaces within the caller's. The harm is to identity:
- The caller can act as the victim, and the audit log records the victim.
- The identity provider's MFA and sign-in policy are bypassed for that account.
- The victim's SSO sessions stop working, because every request compares the token's credential fingerprint with the row's password hash (`auth_service.py:296-299`).
- The local password keeps working after the user is removed at the identity provider, unless SCIM also deactivates the row.

**Fix:** reject `password` when `auth_provider` is not `local`, and reject local login for non-local accounts. Hide the field in the UI for SSO rows.

### D2 (Medium). CSRF protection depends on `SameSite=Lax` and a framework default; the gateway does not check request origin

*Confirmed by test on the installed FastAPI 0.165.0; the behaviour of older releases is from the dashboard reviewer's test and was not re-run.* `routes/auth.py:56-65`, `main.py:116-124`, `auth_service.py:412-463`, `dashboard/src/api/client.ts:507-535`

The session cookie is `SameSite=Lax`. The gateway has no `Origin` or `Sec-Fetch-Site` check and requires no custom header. A cookie-authenticated `POST /v1/api-keys` with `Origin: https://evil.example` and `Sec-Fetch-Site: cross-site` returned `200`. A fully cross-site page is still stopped by `Lax`. A page on a **same-site** origin (a sibling subdomain, or another port on localhost) is not.

Two things are then exposed:
- **Body-less POST routes**, which need no preflight: session stop, recording start and stop, canary promote, webhook test, logout (`routes/private.py:1113, 1146, 1207, 792`; `routes/projects_webhooks.py:207`).
- **JSON routes**, on older FastAPI releases only. The installed version rejects a JSON body sent as `text/plain` or without a content type (`422`). The declared floor is `fastapi>=0.115.0` with no lock file, and the reviewer found that the floor version parses such a body as JSON. On such a build a same-site page could create a `system_admin` API key through a signed-in administrator.

**Fix:** on cookie-authenticated unsafe methods, reject requests whose `Origin` or `Sec-Fetch-Site` is not same-origin, or require a header the dashboard always sends. Raise the FastAPI floor and set strict content-type handling explicitly.

### D3 (Low). Dependencies are unpinned, so images are not reproducible

*Confirmed by reading and by tool output.* `packages/*/pyproject.toml`, `packages/*/Dockerfile*`

Every Python dependency is a `>=` floor and there is no lock file. The Dockerfiles resolve at build time, so the scans below describe this machine's environment and not a future image. Base images are pinned by tag, not by digest. D2 is one concrete consequence. Another: the CLI declares `typer>=0.12.0`, and Typer releases before 0.23 print local variables in tracebacks, which on an HTTP error would include secret values passed to `secrets set` (`cli/main.py:23-27, 379-456`). The installed 0.29.2 does not.

**Fix:** commit a lock file (`uv lock`), install from it in the Dockerfiles, and pin base images by digest. Pass `pretty_exceptions_show_locals=False` to Typer.

### D4 (Low). Smaller dashboard and CLI issues

*Confirmed by reading (dashboard reviewer); spot-checked.*

- **`?org=` deep link** switches and persists the active organization without confirmation (`dashboard/src/App.tsx:94-100, 130-137, 222-229`). A link can make an administrator's next write land in another tenant's namespace.
- **"Open Daily Room"** links to a URL that a tenant's own Daily endpoint returns (`transports/daily.py:63-65`, `dashboard/src/pages/Playground.tsx:1697-1705`). It is a phishing link behind a trusted label, not script execution.
- **Credentials in query strings.** `/ws/{provider}?token=` and the telephony webhook accept the long-lived telephony secret or an API key in the URL (`routes/public.py:154-175, 1213-1218`), and nginx access logging is disabled only for the health check (`dashboard/nginx.conf.template:29`).
- **CLI** sends the Bearer key to any `PIPECAT_K8S_URL`, including plain `http://` on a non-loopback host, without a warning (`cli/main.py:105-111`).
- **Test scripts.** `scripts/test_outside_cluster_transports.py` runs `kubectl patch` and `kubectl set env` against the current context without checking that it is a kind cluster (`:475-487, 917-929, 999`), and starts coturn with static `pipecat:changeme` credentials (`:417-427`). Several kind scripts only pass with `auth.mode=optional`.
- **Fonts.** `dashboard/index.html:12-17` loads Google Fonts, which the production CSP blocks. Self-host them for air-gapped installs.

### Scans

| Check | Result |
|---|---|
| `npm audit --package-lock-only` (dashboard) | 0 known vulnerabilities in 123 packages |
| npm lockfile | every entry has an integrity hash and resolves to registry.npmjs.org; the Dockerfile uses plain `npm ci` |
| `pip-audit` on the local `.venv` (111 packages) | advisories only for the local `pip 25.0.1`, which is not shipped |
| Secrets in tracked files and history (regex sweep over `git log --all -p`) | test fixtures only; gitleaks and trufflehog were not available |
| Root `.env` | never committed, gitignored, and excluded by `.dockerignore`; its values do not appear in the tree or history |

The earlier development defaults (`admin123`, the `dev-insecure-*` secrets, the LiveKit dev key) remain in git history. They are blocklisted at startup (`config.py:17-28, 239`).

---

## E. Helm chart, cluster posture and images

Method: the chart, `deploy/kind`, all Dockerfiles, the operator and `k8s_client.py` were read in full by a dedicated reviewer, who ran about 45 `helm template` probes. For every finding rated Medium or above I re-ran the render or re-read the cited code. No cluster was contacted, so NetworkPolicy statements assume an enforcing CNI.

The default render is in good shape: every chart-owned secret is randomly generated, no published default appears, all default Services are ClusterIP, no workload uses host namespaces, hostPath or privileged mode, and agent pods have no ServiceAccount token.

### E1 (High if the registry namespace is not yours; otherwise Low). First-party images are unqualified names with the mutable `dev` tag

*Defaults confirmed by render; registry ownership not checked.* `values.yaml:14, 73-74, 90-91, 199, 267-268`

The default render uses `pipecat-k8s/gateway:dev`, `pipecat-k8s/operator:dev`, `pipecat-k8s/dashboard:dev` and the runner `pipecat-k8s/runner-base:dev`, with `global.imageRegistry` empty. On a real cluster an unqualified name resolves to Docker Hub. Agent pods are forced to pull on every start (`pod_builder.py:187`), and the gateway substitutes the default runner image whenever bot code is uploaded without an image (`routes/private.py:286`).

I did not query any registry. **Please check who controls the `pipecat-k8s` namespace on Docker Hub.** If nobody you trust does, whoever registers it can run code as the gateway (which holds every platform secret) on any node that has not pre-loaded the image, and inside every bot-code agent pod.

**Fix:** use fully qualified image names with a release tag and digest. Under `productionGuard`, fail when a first-party image has no registry host or uses `dev` without a digest.

### E2 (Medium). `productionGuard` and the startup check both miss the settings that grant the most

*Confirmed by render and by reading.* `templates/validate.yaml:28-48`; `config.py:217-280`; `auth_service.py:424-429, 445-481`

With the guard on (the default), each of these rendered without error:

| Value | Effect | Caught at gateway startup? |
|---|---|---|
| `gateway.privateApiKeys=dev-token` (any weak value) | a static private key is `system_admin` on `*` | **No** |
| `gateway.auth.mode=optional` | anonymous `system_admin` while no private key exists | **No** |
| `gateway.auth.scim.bearerToken=changeme` | cluster user administration | Yes (`config.py:231, 239-242`) |
| `rbac.admissionPolicy.enabled=false` | removes the only limit on where the gateway can bind its tenant role (E4) | No |
| `global.agentsNamespace=kube-system` | binds the tenant roles in `kube-system` | The operator refuses to reconcile there; the RBAC grant stands |
| `global.allowInsecureDefaults=true` | turns every startup refusal into a log warning (`config.py:287-290`) | n/a |

`validate.yaml` checks six secrets for length and known defaults. Static API keys are not among them, although the kind verification script hard-codes `dev-token` and `pk_dev_test` (`deploy/kind/scripts/verify-pcc-sdk-compat.py:22, 102`). SAML and SCIM settings added in `765abc4` have no chart-side guard at all; the open-registration guard exists for OAuth only (`validate.yaml:20-26`).

This is the same class as the earlier C2. The specific bypasses C2 named are fixed.

**Fix:** add static API keys, the SCIM token and the OAuth client secret to the guard list. Under the guard, fail on `auth.mode=optional`, `allowInsecureDefaults=true`, a disabled admission policy, and an agents namespace that is reserved. Add API-key strength and `auth_mode` to `security_problems()`.

### E3 (Medium). Rendering without cluster access silently weakens three protections

*First two points confirmed by render; the third by the reviewer's reading of `validate.yaml:67-68`.* `_helpers.tpl:57-97, 258-296`

`helm template`, and GitOps tools that render client-side, have no `lookup`.

- **Egress.** The gateway and operator egress policies render the apiserver rule with ports 443 and 6443 and **no destination**. That allows those ports to every address, including the private and metadata ranges the next rule excludes. `values.yaml:456-458` documents this; nothing enforces it.
- **Secrets.** Generated secrets are re-randomized on every render: two consecutive `helm template` runs produced different values for all nine generated keys (admin password, JWT, session, internal, proxy, Redis, TURN, and the LiveKit key and secret). A tool that applies each render rotates them on every sync. The bootstrap admin is created only once, so its password then no longer matches the Secret.
- **`existingSecret`.** Its validation is skipped when the Secret cannot be looked up.

**Fix:** under the guard, fail when `apiServerCidrs` is empty and the lookup returned nothing, and never emit a rule without `to`. Document that GitOps installs must set `apiServerCidrs` and `existingSecret`.

### E4 (Medium, after a gateway compromise). One admission policy stands between the gateway and cluster-wide Secrets, and the gateway can remove tenant network isolation

*Confirmed by reading; the disabled-policy render confirmed.* `templates/rbac.yaml:36-54, 80-101, 224-284`; `_helpers.tpl:304-306`; `operator/main.py:292-305`

The move to per-namespace RoleBindings fixed the earlier H2 in structure. Two residual paths remain for an attacker who controls the gateway:

- The gateway may create RoleBindings to its tenant ClusterRole. Only the ValidatingAdmissionPolicy restricts which namespaces. With the policy disabled (a setting the guard accepts, and the likely workaround on clusters older than 1.30, since `Chart.yaml` declares no `kubeVersion`), the gateway can bind the role in `kube-system` and read every Secret there.
- The tenant role grants `networkpolicies` update and patch, and `pods` patch. The isolation policy selects pods by the `managed-by` label, there is no namespace-wide default deny, and the operator checks only that a policy with the expected name exists. The gateway can rewrite the policy or strip the label from a pod.

**Fix:** fail under the guard when the policy is disabled or its API is missing. Add a default-deny for tenant namespaces that the gateway cannot edit (AdminNetworkPolicy or the CNI's cluster-scoped equivalent). Have the operator compare the policy spec, not just its name.

### E5 (Medium). Behind an Ingress or HTTPRoute, all clients share one login rate-limit bucket

*Confirmed by reading and by render.* `rate_limit.py:91-100`; `templates/gateway.yaml:120-124`; `templates/httproute.yaml:26-63`; `values.yaml:104-107`

The chart always sets `PIPECAT_PROXY_SHARED_SECRET`. When it is set, `client_ip` returns the TCP peer for any request that lacks the nginx header, and never reaches the `trusted_proxies` branch. The HTTPRoute and Ingress send `/v1`, `/auth`, `/scim` and `/ws` straight to the gateway, so the peer is the ingress proxy and `gateway.trustedProxies` has no effect.

**Impact:** about 21 failed logins per minute from anyone lock every user out of password and SAML sign-in, and audit rows record the proxy's address. Those routes also bypass nginx, so its security headers do not apply to them.

**Fix:** honour `trusted_proxies` when the proxy-secret header is absent and the peer is listed, or route the API prefixes through the dashboard nginx.

### E6 (Medium). Tenant resource controls have gaps

*Confirmed by reading.* `common/profiles.py:36-52`; `values.yaml:23-34`; `operator/pod_builder.py:52-81, 241`

- `spec.resources` passes arbitrary resource names through, including a `gpu` shorthand. The ResourceQuota covers pods, CPU, memory and object counts, not extended resources or ephemeral storage. One tenant can claim every GPU.
- Agent containers have a writable root filesystem and no ephemeral-storage limit, so a pod can fill a node's disk.
- There is no object-count quota for `PipecatAgent`, the org `maxAgents` quota is optional and bypassable (B1), and every agent is reconciled on a 5-second timer by one operator.
- The termination grace period can be four hours, under a `maxUnavailable: 0` disruption budget.

**Fix:** allowlist resource names in the operator, and add extended-resource, ephemeral-storage and `count/pipecatagents.pipecat.ai` entries to the quota and LimitRange.

### E7 (Low). Agent egress to the public internet has no port restriction

*Confirmed by render.* `_helpers.tpl:418-422`

Agent pods may reach any public IPv4 address on any port and protocol. Private, link-local, CGNAT and metadata ranges are excluded, and all IPv6 is denied by omission. So the "DNS only to cluster DNS" rule holds for private addresses only, and node public IPs, a public apiserver endpoint and the platform's own load balancers are reachable unless listed in `networkPolicy.extraDeniedCidrs` (default empty). The missing ServiceAccount token limits the apiserver case to anonymous endpoints.

### E8 (Low). Other chart items

*Confirmed by render or reading (reviewer).*

- **Control-plane ingress.** Only Redis has an ingress policy. Any non-agent pod in the cluster can reach the gateway on 8000 (including `/internal`, `/docs`, `/openapi.json`) and the unauthenticated metrics ports.
- **Redis.** One shared password, passed on the command line, no TLS, `emptyDir` storage. With SIP or egress enabled, the LiveKit components hold it too. Losing the Redis pod clears the JWT logout deny-list, so logged-out tokens work again until they expire. A holder of the password can rewrite the pod registry the gateway routes sessions by; that chain was not traced end to end.
- **Operator RBAC.** Cluster-wide `pods` read lets a compromised operator read the inline environment of every workload in the cluster (`rbac.yaml:111-116`).
- **Operator rollout.** The operator Deployment has no secrets checksum annotation, so it keeps old secrets after a rotation until restarted (`operator.yaml:16-19`).
- **Node sharing.** Agent pods get no `runtimeClassName`, user namespace or platform node selector, so tenant code shares nodes and a kernel with the control plane.
- **Exposure toggles.** `gateway.service.type=NodePort` publishes port 8000 unfiltered, including `/internal`. `livekit.httpRoute` routes `/` to LiveKit, which exposes its admin API.
- **Hardening.** `readOnlyRootFilesystem` is missing on the dashboard, coturn, livekit-sip and livekit-egress.

---

## F. Status of the findings in `security-review-2026-11-24-combined.md`

Method: a dedicated reviewer read each code path in the current tree and diffed every line removed since `9867b4f` for lost controls; none was. Rows marked **me** I also read or tested myself. Chart, nginx, Dockerfile and CLI rows rest on reads and `helm template` renders, not on a running cluster.

A finding is **Partial** only when a sub-claim the original review named is still open.

| ID | Status | Where | Note | Checked |
|---|---|---|---|---|
| C1 | Fixed | `operator/pod_builder.py:149-163`; `routes/internal.py:28-66` | Pods get per-pod derived keys; callbacks need a session-bound token the runner cannot mint, a per-pod HMAC and a nonce | me |
| C2 | Fixed | `templates/_helpers.tpl:57-97`; `templates/validate.yaml:28-59`; `config.py:217-293` | Secrets are generated; the startup guard runs in the real entrypoint. New forms of the same class: E2 | me (render) |
| C3 | Fixed | `routes/public.py:942-977, 1033-1057` | Bearer only, never the cookie; content types and headers allowlisted; CSP sandbox; runner serves no docs | me |
| H1 | Fixed | `routes/public.py:656-690` | The platform Daily key goes only to the platform URL | me |
| H2 | Fixed | `templates/rbac.yaml` | Per-namespace RoleBindings behind an admission policy. Residual: E4 | reviewer |
| H3 | Fixed | `config.py:89-93, 247-279`; `db.py:407-415, 1130-1136` | Default role `viewer`, no first-user admin, closed registration; SAML follows the same rules | me |
| H4 | Fixed | `config.py:39` | `auth_mode` is a `Literal`; the reviewer confirmed `Enforced` and `enforce` are rejected | me (read) |
| H5 | **Partial** | `routes/private.py:1159-1176, 1219-1230` | Runner metrics are isolated. Recording start and stop still do not require an active session; see also C4 | me |
| H6 | Fixed | `db.py:182-208`; `common/state.py:95-105` | Completion is an atomic transition; release compares the owner | reviewer |
| H7 | **Partial** (Low) | `routes/pcc_compat.py:408-422`; `operator/main.py:292-305` | Native paths fail closed. Other writers skip the check (B1) and the operator backstop checks the policy name only | me |
| H8 | Fixed | `routes/pcc_compat.py:252-262` | Org keys are bound to the org's namespace | me |
| H9 | Fixed | `ssrf.py:154-219` and every tenant-influenced call site | Connect-time IP check, no redirects; loopback, rebinding and mixed DNS answers were blocked in the reviewer's test | me (read) |
| H10 | Fixed | `config.py:55`; `routes/auth.py:56-65` | Secure `__Host-` cookie by default | me |
| H11 | Fixed | `templates/gateway.yaml:9-31, 112` | Database on a PVC that survives uninstall | reviewer |
| M1 | **Partial** | `routes/private.py:257-271` | Namespace allowlisting is fixed. The Secret-type check is on one route only: B1 | me (test) |
| M2 | Fixed | `operator/pod_builder.py:52-81, 187` | Operator allowlists ServiceAccount, placement and ConfigMap. Residual: E6 | me |
| M3 | Fixed | `runner/server.py:573-608, 643-663` | Session-token middleware on every non-control route; missing key fails closed | reviewer |
| M4 | **Partial** (Low) | `templates/_helpers.tpl:267-296` | DNS, except-list and ports fixed. Degrades without `lookup`: E3 | me (render) |
| M5 | Fixed | `templates/coturn.yaml`; `routes/public.py:237-265` | Per-session TURN credentials, deny list, no TCP relay | reviewer |
| M6 | Fixed | `dashboard/nginx.conf.template:35-43` | Metrics on a separate unrouted port; `/internal` not routed | reviewer |
| M7 | Fixed | `rate_limit.py:87-100` | Forwarded address honoured only with the proxy secret. Side effect: E5 | me |
| M8 | **Partial** | `routes/public.py:1213-1223` | Static keys scoped. Telephony secret unscoped on the webhook route: C2 | me (test) |
| M9 | Fixed | `dashboard/security-headers.conf.template` | CSP, HSTS, frame and nosniff headers on every location | reviewer |
| M10 | Fixed | `routes/audit.py:23-29, 131-148` | CSV cells neutralized; login email validated | reviewer |
| M11 | Fixed | `routes/pcc_compat.py:35-82` | A route class audits every mutating compat call | me |
| M12 | **Partial** (Low) | `routes/projects_webhooks.py:99-119`; `k8s_client.py:772-777` | Grants are revoked. Deletion is database-only: the namespace, agents and Secrets remain, and a new project that reuses the name inherits them | me |
| M13 | Fixed | `routes/public.py:476-490` | One enabled-check for all transports before a pod is claimed | me |
| L1-L7, L9, L10, L12 | Fixed | | JWT revocation on logout, v2-only HMAC, token type checks, ownerReference ownership, subject-only OAuth matching, managed-pod log check, session override gating, loopback kind ports, `npm ci`, no key in `localStorage` | reviewer; L1-L3, L5 me |
| L8 | **Partial** (Low) | `cli/main.py:394-403, 425-444` | Markup escaping fixed. Secrets on the command line are still accepted, with a warning | reviewer |
| L11 | **Partial** (Low) | `templates/gateway.yaml:301-304`; `templates/_helpers.tpl:130-133` | TURN and LiveKit values moved to Secret references. An external Redis URL and the ICE credentials URL still render as plain values | reviewer |
| Nits | Mostly fixed | | Read-only root filesystems, non-writable venv, loopback candidate off, password minimum 12. Still open: image pinning (E1), and `examples/livekit-agent/bot.py:831` logs message content at INFO | reviewer |

Two operational notes from that audit:
- **The existing kind cluster predates the fix for L9.** A read-only `docker ps` showed its control-plane container still publishing ports 8000, 7880 and 7881 on `0.0.0.0`. `kind-up.sh` reuses an existing cluster, so the loopback binding applies only after the cluster is recreated.
- **`delete_project` leaves workloads running** (M12): the deleted organization's warm pods keep running tenant code until someone removes the namespace.

---

## What was not covered

- **No running cluster.** NetworkPolicy and admission-policy enforcement, Pod Security admission and ingress reachability were read and rendered, not exercised.
- **No live identity provider, LiveKit server or browser.** A3, A4, C4 and D2 were established from code and in-process tests.
- **No registry lookups** (E1) and no image or OS-package scanning. Python dependencies resolve at build time, so the local scan does not describe a built image.
- **Not read:** `provider_registry.py`, `providers_catalog.json`, `transports/websocket.py` beyond the handshake limits the earlier review verified, the Alembic migration bodies, and the `b3141bc` changes to `runner/server.py` beyond the lines cited in C1.
- **Read in part only:** `routes/providers.py` (model discovery and its authorization), `examples/livekit-agent/bot.py`, and several dashboard pages that were searched for sinks but not read line by line.
- One hygiene note: `packages/gateway/migrations/` is a second, unused migration tree with different numbering. The gateway runs `packages/gateway/pipecat_k8s_gateway/migrations/`. Delete the stale copy so nobody edits the wrong one.

## Suggested fix order

1. **A1, A2, D1:** identity lifecycle. Strict boolean parsing in SCIM, key ownership and revocation, no local passwords on SSO accounts. These are small changes.
2. **E1:** confirm or change the image names before anyone installs from the chart.
3. **B1, C2, A6:** one validation function for every agent writer; apply the namespace scope on the telephony webhook; make namespace defaults fail closed.
4. **A3, A4:** replace the signature verifier with a maintained library and bind the SAML flow to the browser. Keep SAML off until then.
5. **E2, E3, E5:** extend the guard, fail when the apiserver address cannot be resolved, and fix client-address handling behind an ingress.
6. **C1, C4, D2:** transcript capture opt-in with retention; unambiguous room prefixes; an origin check on cookie-authenticated writes.
7. **E4, E6**, then the Low items.

---

## Appendix: reproduction scripts

The scripts run in-process and need no cluster. They were run from the repository root with `.venv/bin/python`. They are in the session scratch directory, which is not durable; ask if you want them added under `tests/`.

- `/tmp/claude-1000/-home-data-Projects-portfolio-projects-pipecat-kubernetes/1117579c-6101-4da6-ae3a-e8bb0f849cf0/scratchpad/saml_probe.py`: generates a throwaway key and certificate, then calls `saml.validate_saml_response` directly (A3, A4).
- `/tmp/claude-1000/-home-data-Projects-portfolio-projects-pipecat-kubernetes/1117579c-6101-4da6-ae3a-e8bb0f849cf0/scratchpad/saml_interop.py`: builds two responses signed over hand-written exclusive-C14N bytes and shows the verifier rejects them (A4).
- `/tmp/claude-1000/-home-data-Projects-portfolio-projects-pipecat-kubernetes/1117579c-6101-4da6-ae3a-e8bb0f849cf0/scratchpad/e2e_probe.py`: builds the gateway with `create_gateway_app` on fakeredis and a temporary SQLite file, reusing the fake Kubernetes client from `tests/integration/test_enterprise_revisions_quotas_saml_scim.py` (A1, A2, B1, C2).
- `/tmp/claude-1000/-home-data-Projects-portfolio-projects-pipecat-kubernetes/1117579c-6101-4da6-ae3a-e8bb0f849cf0/scratchpad/csrf_probe.py`: same harness; origin handling and the SSO password reset (D1, D2).
