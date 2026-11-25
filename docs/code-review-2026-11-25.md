# Voiceplane code review: best practices, anti-patterns and currency

- **Date:** 2026-11-25
- **Commit:** `56d09ac` on `main`
- **Scope:** the whole repository. That covers the gateway (all routes), operator, runner, common, CLI, examples, Helm chart, Dockerfiles, CI, kind deploy, the dashboard and the test suite.
- **Method:** read-only review in parallel passes per area. Items marked **✔** were re-checked directly in the code by the reviewing session. The rest were checked by the area reviewer against the cited lines. Items marked *(unconfirmed)* were not verified.
- **Baseline at review time:**
  - Unit tests: 124 passed (`pytest tests/unit`).
  - `make helm-lint` passes; `helm template` renders 39 objects.
  - `tsc --noEmit` is clean and `ruff` passes.

---

## 1. Currency: standards, APIs and dependencies

### Kubernetes Ingress vs Gateway API

- **Background.** The `networking.k8s.io/v1` Ingress API is **feature-frozen, not deprecated**. The **ingress-nginx controller was retired in March 2026** and no longer gets security fixes. Gateway API is the recommended successor.
- **How this chart handles it: done right.**
  - Gateway API **v1 HTTPRoute** (`charts/voiceplane/templates/httproute.yaml`) is the recommended path.
  - Ingress (`charts/voiceplane/templates/gateway.yaml:441-486`) is `networking.k8s.io/v1` with `ingressClassName`. It is **off by default** and labelled legacy (`values.yaml:314-316`).
  - There is no `kubernetes.io/ingress.class` annotation and no `service.beta.*`.
  - Removing the Ingress template entirely is an optional follow-up.
- **Sources:**
  - [Ingress NGINX Retirement (kubernetes.io)](https://kubernetes.io/blog/2025/11/11/ingress-Nginx-retirement/)
  - [Steering and SRC statement](https://www.kubernetes.io/blog/2026/01/29/ingress-nginx-statement/%20)
  - [Google OSS blog](https://opensource.googleblog.com/2026/02/the-end-of-an-era-transitioning-away-from-ingress-nginx.html)

### Kubernetes APIs: current

- No removed or deprecated apiVersions (`policy/v1beta1`, `autoscaling/v2beta*`, `batch/v1beta1`, PodSecurityPolicy).
- ValidatingAdmissionPolicy is `admissionregistration.k8s.io/v1`, PDBs are `policy/v1`, and the CRD is `apiextensions/v1`.
- The chart is `apiVersion: v2` with a `kubeVersion` constraint. `kubeVersion >=1.30` is a compatibility floor, not staleness.
- No Bitnami images or charts.

### Out of date

- **✔ GitHub Actions** are several major versions behind and pinned by mutable tag, not commit SHA:

  | Action | Used | Latest |
  |---|---|---|
  | `actions/checkout` | v4 | v7 |
  | `actions/setup-node` | v4 | v7 |
  | `astral-sh/setup-uv` | v5 | v10 |
  | `docker/build-push-action` | v6 | v7 |
  | `docker/setup-buildx-action`, `login-action`, `setup-qemu-action` | v3 | v4 |
  | `actions/upload-artifact` | v4 | v7 |
  | `actions/download-artifact` | v4 | v8 |
  | `azure/setup-helm` | v4 | v5 |

  `pypa/gh-action-pypi-publish@release/v1` is a branch ref (`release.yml:194`).
- **✔ Pipecat has no upper bound.** `packages/runner/pyproject.toml:23` declares `pipecat-ai>=1.17.0`. The examples and the CLI template use `pipecat.pipeline.task.PipelineTask` and `pipecat.pipeline.runner.PipelineRunner`, which are deprecated since 1.3.0 and removed in 2.0. The replacements are `PipelineWorker` and `WorkerRunner`.
  - `runner/types.py:226-299` monkeypatches `PipelineTask.__init__` and `create_transport` at import time inside `contextlib.suppress(ImportError)`. After a 2.0 upgrade the timeline observer would detach silently.
  - Fix: pin `<2`, migrate, and log a warning instead of suppressing.
- **Base images:**
  - `python:3.12-slim` (`deploy/docker/python.Dockerfile:9,50`): 3.12 is security-only.
  - `uv:0.11`: current is 0.13.x.
  - `node:24-alpine` (`dashboard/Dockerfile:2`): now maintenance LTS; 26 is active LTS.
- **`podSecurityStandardVersion: "v1.30"`** (`values.yaml:7`): 1.30 is EOL.
- **livekit/sip** v1.25.0 is one release behind (v1.26.0).
- **Test-only dependencies** (`deploy/kind/enterprise/test-deps.yaml`):
  - `andrius/asterisk:latest` (`:381`) and `rustfs/rustfs:latest` (`:456`) are unpinned.
  - postgres:16 (19 is current), keycloak 26.0 (26.8.x) and dex v2.41.1 (v2.46.x) are behind.
- **kind:** `kind-config.yaml` has no node `image:`, so the Kubernetes version follows the installed kind binary.
- **`azure/setup-helm@v4`** has no `version:`, so CI may use Helm 4 while local is Helm 3.17 *(default unconfirmed)*.
- **`pytest-asyncio>=0.24`** is too loose: 1.0 removed the `event_loop` fixture. Pin `>=1.0,<2`.
- **Internal workspace pins:** `voiceplane-common>=0.1.0` and the others are published without an upper bound; use `~=0.1`. `requires-python>=3.11` does not match ruff `target-version = "py312"`, and CI only tests 3.12.

### Current, no action needed

- **Python code:**
  - FastAPI lifespan (not `on_event`), Pydantic v2 and pydantic-settings.
  - SQLAlchemy 2.0 `select()`, `kubernetes_asyncio`.
  - No `datetime.utcnow()`, `asyncio.get_event_loop()`, `typing.List`/`Optional`, `pkg_resources`, passlib or python-jose.
- **Dashboard:**
  - React 19.3, Vite 8.3, TypeScript 7.0, Tailwind 4.3 and plugin-react 6.3 (only patch bumps outstanding).
  - Uses `createRoot`, with no `forwardRef` or `defaultProps`.
- **Third-party chart images:** livekit-server v1.13.11, egress v1.15.0, coturn 4.19.2, valkey 9.2 and nginx-unprivileged 1.30 are all current.
- **Dependencies:** they resolve to their latest versions, except `livekit-api` 1.x, which pipecat caps below 2.

---

## 2. Security findings (ranked)

### High

**S1. ✔ A client session token can place PSTN calls to any number (toll fraud).**
`packages/gateway/voiceplane_gateway/routes/public.py:1739-1753` and `:1533-1572`.
- **What's wrong:**
  - `public_transfer_session` accepts the per-session `sessionToken` that is handed to the browser, so `principal` is `None`.
  - A warm transfer then calls `create_sip_participant(sip_call_to=req.transferTo)` on the tenant's outbound trunk. That includes plain browser LiveKit sessions.
  - `transferTo` is only length-checked (`common/models.py:661`, 2–256 chars). There is no E.164 check, no allowlist and no rate limit.
  - `_resolve_outbound_sip_trunk_id` fails closed when no trunk is configured, so this applies to tenants that have an outbound trunk.
- **Nature:** the docstring says sessionToken access is intended, so this is a design flaw rather than an auth bypass.
- **Fix:** require an API key for transfer, or check against a per-agent allowlist. Add E.164 validation and a per-session rate limit.

**S2. ✔ A demoted system_admin keeps the `*` namespace scope.**
`routes/auth.py:603-620`; `db.py:725-751`; `db.py:695-705` (`upsert_federated_user`).
- **What's wrong:** `PATCH /v1/admin/users/{id} {"role":"admin"}` without `allowedNamespaces` leaves `["*"]` in place. SSO role sync has the same gap when `sync_role` is on but no group→namespace map exists.
- **Effect:**
  - `*` still passes `enforce_namespace_access` (`auth_service.py:139`) and `can_manage_scoped_resource` (`:209`).
  - `_key_within_owner_scope` (`db.py:158`) keeps the user's API keys alive.
  - So the user remains admin across every tenant.
- **Fix:** remove `*` whenever the role drops below system_admin. Require explicit namespaces, or fall back to the default namespace.

**S3. ✔ Deleting a project leaves the tenant's data, and recreating the namespace re-adopts it.**
`routes/projects_webhooks.py:130-164`; `db.py:942-979`; `k8s_client.py:784-817`.
- **What's wrong:**
  - The K8s namespace is never deleted; no `delete_namespace` exists anywhere.
  - Provider Secrets, code ConfigMaps, DB sessions, recordings, timelines and webhook delivery rows all remain.
  - Agent cleanup swallows its errors, and is skipped entirely when `k8s.connected` is false.
  - `ensure_namespace` adopts any namespace already labelled `voiceplane.io/tenant=true`.
- **Effect:** a new customer given the same namespace can mount the old tenant's `ai-provider-secrets` through `secretRefs`, and can read old sessions and recordings. Orphaned agents keep running and spending provider keys.
- **Fix:** delete the namespace, or refuse to reuse a non-empty one. Purge DB rows by namespace. Make cleanup fail closed (409/502).

**S4. NetworkPolicy covers only the gateway, operator and Redis.**
`charts/voiceplane/templates/networkpolicy.yaml`.
- **What's wrong:**
  - LiveKit, SIP, coturn, the dashboard and egress have no policy, and there is no namespace default-deny.
  - Egress runs headless Chrome with `enable_chrome_sandbox: false` (`livekit-egress.yaml:63`) and has unrestricted network egress, including 169.254.169.254 and the API server.
- **Fix:** add a default-deny plus per-component policies. Reuse `voiceplane.deniedCidrs`, and allow S3/GCS on port 443 only for egress.

**S5. Release supply chain.**
`.github/workflows/release.yml`, `ci.yml`.
- **What's wrong:**
  - Actions are pinned by tag in jobs that hold `packages: write` and `id-token: write`.
  - There is no Trivy or Grype scan, SBOM, cosign signing, provenance attestation or chart signing.
  - The release does not depend on CI passing.
  - There is no Dependabot or Renovate config.
- **Fix:** pin to full SHAs and add Dependabot for `github-actions`. Add `sbom: true` and `provenance: mode=max`, cosign keyless signing with `attest-build-provenance`, a Trivy gate, and `helm push` followed by cosign.

### Medium

**S6. ✔ The Twilio WebSocket signature is static, replayable, and overrides the token binding.**
`routes/public.py:196-205`.
- **What's wrong:**
  - The signature is HMAC-SHA1 over a constant URL, with no timestamp or nonce.
  - On success it returns before the token branch, so the token's `jti` is never consumed, its `exp` is never checked, and the result grants the whole static scope.
  - The other six telephony providers have no carrier-level verification; they rely on the token alone.
- **Effect:** anyone who captures one handshake can open unlimited sessions.
- **Fix:** still validate and consume the token after the signature check, and bind the scope to the token's `ag`/`ns`.
- *(Unconfirmed: whether Twilio preserves the query string on `<Stream url>`.)*

**S7. ✔ Long-lived credentials are accepted in the telephony WebSocket query string, and logged.**
`routes/public.py:207-229`.
- **What's wrong:** `?token=` accepts the static `telephony_auth_secret`, env pk_/sk_ keys and DB public or private keys. These are not single-use and not bound to an agent. Uvicorn's WebSocket access log prints the query string, and nothing redacts it.
- **Fix:** allow only single-use typed telephony tokens in the URL, and accept static secrets only through a header. Reject `sk_` here, and add an access-log filter that redacts `token=`.

**S8. Model discovery can send a stored key to a caller-chosen URL.**
`routes/providers.py:356-387`; `k8s_client.py:694-722`.
- **What's wrong:** the "no stored secrets to a custom baseUrl" guard only covers an explicit `baseUrl` in the request.
  - If `secretSetName` is omitted, `get_secret_value` scans every managed secret per key, so the URL and the key can come from different sets.
  - Or an operator can add `OPENAI_BASE_URL=https://evil` to a set through `configure`, then run discovery.
  - The same applies to custom-llm, openai-realtime and openai-stt.
- **Severity:** this stays within one tenant.
- **Fix:** require `secretSetName`, read the URL and key from the same set, and apply the trusted-origin check to `saved_url` too.

**S9. SCIM tokens are cluster-wide and can modify any non-system_admin account.**
`routes/scim.py:66-86`, `:497-642`.
- **What's wrong:**
  - Every token becomes `admin` with `["*"]`.
  - PUT, PATCH and DELETE accept local and OAuth2 users, not only SCIM or SAML ones.
  - Entitlements skip `enforce_registered_namespace` and the `POD_NAMESPACE` reserved check.
  - `userName` only needs to contain "@".
- **Effect:** a leaked token can deactivate every local admin (break-glass lockout) or promote a viewer.
- **Fix:** only change rows where `auth_provider in {scim, saml}`, scope tokens per tenant, and validate namespaces and email format.

**S10. SCIM PATCH reports success for changes it did not make.**
`routes/scim.py:231-261`.
- **What's wrong:**
  - Filtered paths (`emails[type eq "work"].value`, `roles[primary eq "True"].value`) and `name.givenName`/`familyName` are silently dropped with a 200. Entra ID sends these.
  - `remove` on `roles` returns the current role (`:221`), so the IdP never downgrades the user.
  - A missing `op` is treated as replace, and an unknown `op` is skipped.
- **Fix:** return 400 `invalidPath`/`noTarget` per RFC 7644 §3.5.2, and make `remove roles` fall back to the default role.

**S11. ✔ Login fails open: the dummy hash works as a password (latent).**
`routes/auth.py:55`, `:123`.
- **What's wrong:** `candidate_hash = (user.password_hash if is_local else None) or _DUMMY_PASSWORD_HASH`. A local account with a NULL or empty hash would accept `voiceplane-dummy-timing-equalizer`.
- **Reachability:** no current path creates such a row. However, `db.create_user(password=None)` defaults to `auth_provider="local"`.
- **Purpose of line 55:** the scrypt hash at import is a good timing-equaliser against user enumeration.
- **Fix:** track `used_dummy` and always deny when it is set.

**S12. Changing or resetting a password doesn't revoke API keys.**
`routes/auth.py:230`; `db.py:747`. `_revoke_owner_keys` only removes keys that exceed the owner's scope, so keys an attacker minted earlier survive the reset.

**S13. Anyone can lock a user out through the login rate limit.**
`routes/auth.py:112-117`. The limit is 20 per minute per email, counts successful attempts too, and is enforced before verification. There is no progressive back-off. Count only failures, add back-off, and key the bucket on IP plus email.

**S14. SIP trunk endpoints return raw LiveKit objects.**
`routes/private.py:1452-1465`, `:1539-1551`. LiveKit's trunk info carries `auth_password`, and if it is present the SIP digest credentials go back to admins *(unconfirmed whether LiveKit returns it)*. Strip `auth_password`/`auth_username`.

**S15. Upstream exception text is sent to clients.**
- **Where:** `public.py:1224,1323,1413,1576,1610`; `private.py:1206,1254,1521,1550,1583,1614,1643,1702,1733,1741`.
- **What's wrong:** `detail=f"...{exc}"` leaks internal URLs, Twilio account SIDs and LiveKit error bodies.
- **Fix:** log on the server and return a generic message.

**S16. HMAC keys are plain values in the pod spec.**
`packages/operator/voiceplane_operator/pod_builder.py:171-182`. `VOICEPLANE_RUNNER_COMMAND_KEY` and `_CALLBACK_KEY` are literal env values, readable by anyone with `pods/get`. Use a per-pod Secret owned by the pod, referenced with `secretKeyRef`.

**S17. The admission policy doesn't enforce PSA labels.**
`charts/voiceplane/templates/rbac.yaml:258-264`. The gateway sets `enforce=restricted` without `enforce-version` (`k8s_client.py:804-806`), while the chart pins a version (`namespaces.yaml:10`). Add CEL that requires `restricted`, and pass the pinned version to the gateway.

### Low

- **Bootstrap admin password:** the generated password is logged at WARNING (`main.py:246-252`). This only happens when no password is supplied, and the chart supplies one.
- **Change-password:**
  - No rate limit on the `currentPassword` check.
  - No `max_length` on `currentPassword`.
  - The caller's own session dies because no new cookie is issued (`auth.py:204-239`).
- **OIDC** (`auth_service.py:587-676`):
  - No `id_token` is parsed (no nonce, issuer, audience or JWKS check). PKCE plus browser-bound state plus userinfo is defensible.
  - `?error=` returns 422.
  - Network errors and `KeyError` surface as 500.
  - GitHub is detected with a substring match.
- **SSO `admin_emails`** (`db.py:672`): only applied when an account is first created, so removing an email never demotes the user.
- **Password hashing** (`voiceplane_common/auth.py:100`): scrypt N=2^14 is below OWASP's 2^17, and the parameters aren't stored in the hash.
- **IdP-initiated SAML** (off by default): enabling it allows login CSRF.
- **SAML ACS** (`auth.py:427`): the whole body is buffered before the 512 KB check.
- **Production config:** `config.security_problems()` does not reject `cookie_secure=False` in production.
- **Plain-string secrets:** config secrets are plain `str` rather than `SecretStr`.
- **Viewer access to pod logs:** viewers can read raw pod logs (`private.py:861`), which can contain transcripts. That is inconsistent with the viewer redaction applied to timelines.
- **WebSocket replay check:** skipped when the token has no `jti` (`public.py:1864`).
- **Webhooks:**
  - The secret is stored in plaintext and there is no rotation endpoint.
  - A caller-supplied secret has no minimum length.
  - `http://` URLs are allowed.
  - The envelope has no event or delivery ID, so receivers can't de-duplicate.
  - Manual retry ignores `is_active` and can race the worker.
  - `create_webhook` skips `enforce_registered_namespace`.
- **Recording upload** (`internal.py:177-244`):
  - It ignores `autoRecord` and the session status, so a runner can replace a recording for about 65 minutes.
  - `duration_ms` and Content-Type are not covered by the signature.
  - A different Content-Type orphans the previous object.
- **SSRF allowlist is global:** `allowed_internal_hosts` applies to every tenant. Discovery reflects 200 characters of the upstream body.
- **Metrics NetworkPolicy:** port 9090 is hard-coded (`networkpolicy.yaml:209,232`) although `metricsPort` is configurable. Empty `metricsIngressPeers` allows any source.
- **`redis.externalUrl`** goes into plain env (`gateway.yaml:65`), so credentials in the URL would sit in the Deployment spec.
- **API-server CIDRs** are frozen at install time by `lookup` (`_helpers.tpl:400,415`).
- **`release.yml`:**
  - `:141` interpolates `${{ secrets.GITHUB_TOKEN }}` directly into `run:`.
  - The version regex (`:38`) is unanchored.
  - `npm ci` runs without `--ignore-scripts`.
- **Tenant pods** don't set `enableServiceLinks: false` (`pod_builder.py:293`).
- **Dashboard CSRF:** solid. `csrf.py` uses `Sec-Fetch-Site` with an `Origin` fallback, plus a strict JSON content type. GET routes were not audited for side effects.

---

## 3. Correctness and robustness findings

### High

**C1. ✔ The example bot and the `voiceplane init` template can't hold a conversation.**
`examples/livekit-agent/bot.py:107,812`; `packages/cli/voiceplane_cli/main.py:173-200`.
- **What's wrong:**
  - The STT→LLM→TTS pipeline `[transport.input(), stt, llm, tts, transport.output()]` has no context aggregator.
  - In pipecat 1.17, `OpenAILLMService.process_frame` only runs a completion on an `LLMContextFrame` (`services/openai/base_llm.py:710`), so the LLM never responds.
  - `LiveKitParams(vad_analyzer=...)` is no longer a field (`'vad_analyzer' in LiveKitParams.model_fields` is `False`) and is silently ignored, so the prewarmed Silero VAD is never used.
- **Fix:** add `LLMContext` plus `LLMContextAggregatorPair`, put the VAD where pipecat 1.x expects it, and add a smoke test that builds the pipeline.

### Medium

**C2. ✔ Revision and timeline numbering races.**
`db.py:1305-1316`, `:1329/1357`, `:1710`, `:2318`, `:2412`; migrations `0002:42`, `0003:42`.
- **What's wrong:**
  - `ix_agent_revisions_ns_agent_num` and `ix_session_events_session_seq` are not unique, so the `IntegrityError` retry is dead code.
  - Only a per-process `asyncio.Lock` serialises writers.
  - `_key_lock` calls `locks.clear()` once it holds more than 2048 keys, dropping locks that may still be held.
- **Effect:** breaks with `gateway.replicas > 1` (the default is 1).
- **Fix:** add unique constraints in a new migration, keep the retry, and remove `clear()` (or use a `WeakValueDictionary`).

**C3. Retention purge can leave audio files behind for good.**
`db.py:1829-1837`, `main.py:65-72`. Rows are committed as deleted before the object store delete. If that delete fails, nothing points at the file any more. Delete the object first, or mark rows `pending_delete`.

**C4. Session start leaks resources on failure.**
`routes/public.py:967-1036`, `:506-507`.
- **What's wrong:**
  - After `claim_pod`, the minting step and the `redis.set` calls run outside any `try`.
  - The SIP-bridge rollback runs its cleanup steps one after another, so if the first fails the pod is never released.
  - The main start path (`:623-661`) does isolate each step, so the two paths have drifted apart.
- **Fix:** one shared start routine with try/finally and each cleanup step isolated.

**C5. The session HTTP proxy buffers whole responses and passes hop-by-hop headers.**
`routes/public.py:1803-1823`, `:105-124`.
- **What's wrong:**
  - `content=upstream.content` has no size cap; requests are capped at 10 MiB but responses are not.
  - `keep-alive`, `te`, `upgrade`, `proxy-authorization`, `trailer` and headers named in `Connection` are not stripped.
- **Fix:** stream the response with a byte cap and strip the RFC 7230 hop-by-hop set.

**C6. HA: a non-leader operator replica can consume events and remove the finalizer.**
- **What's wrong:**
  - The custom Lease (`operator/leader.py`) gates handlers (`main.py:617,725`), but kopf runs without peering or `--standalone` on every replica.
  - A non-leader marks events as handled.
  - `@kopf.timer` sets `requires_finalizer=True`, so a non-leader that processes the deletion lets kopf remove the finalizer, and the leader's Redis cleanup never runs.
- **Effect:** only matters with more than one replica (the default is 1).
- **Fix:** use kopf native peering with priorities, or drop the custom Lease.

**C7. An invalid CR is retried forever.**
`operator/main.py:280`, `:699-712`.
- **What's wrong:** `VoiceAgentSpec.model_validate` is unguarded, and the handlers set no `retries` or `backoff`.
- **Example:** CEL (`voiceagent-crd.yaml:118`) allows `minAgents: 20` with `maxAgents` unset. Pydantic then defaults `maxAgents=10` and fails validation.
- **Fix:** catch `ValidationError`, patch `phase: Rejected`, and raise `kopf.PermanentError`. Add `default: 10` to the CRD.

**C8. The status cache can freeze a wrong status.**
`operator/main.py:651-653`, `:625`. Non-404 PATCH errors are swallowed, but the cache is updated anyway, so a failed write is never retried. Only cache after a successful write.

**C9. Some pod-template inputs are missing from the revision hash.**
`pod_builder.py:156-159,296` vs `crd.py:272-293`. `scaling.reusePolicy` and `session.drainGracePeriodSeconds` affect the pod but are not fingerprinted, so changing them leaves warm pods on the old behaviour. The docstring says transports are fingerprinted; they are not.

**C10. The drain grace has no headroom before SIGKILL.**
`pod_builder.py:296`; `runner/cli.py:52-62,76`; `server.py:734-755`. `terminationGracePeriodSeconds` equals the drain grace, so the recording upload and completion callback race the kubelet's SIGKILL. Set the pod grace to drain plus ~30s.

**C11. Every pod event triggers a full reconcile.**
`operator/main.py:737-751`.
- **What's wrong:**
  - Each event does a GET on the CR, a LIST of pods, Redis calls and a status PATCH, including events caused by the operator's own label patches. Scale-ups become O(N²).
  - Demand signals arrive over at-most-once pub/sub, so the 15s timer is the only backstop.
- **Fix:** debounce triggers per agent and ignore self-caused events.

**C12. Helm: enabling HTTPRoute or Ingress silently breaks `/v1` and `/ws`.**
`networkpolicy.yaml:167-209`. The gateway-ingress policy blocks an out-of-namespace Gateway data plane unless `networkPolicy.gatewayIngressPeers` is set.
- **Fix:**
  - `fail` at render time when httpRoute or ingress is enabled with empty peers.
  - Check `.Capabilities.APIVersions.Has "gateway.networking.k8s.io/v1/HTTPRoute"`.
  - Refuse Ingress and HTTPRoute together.

**C13. The CRD lives in `crds/` (Helm never upgrades it), and its schema is weak.**
- **Where:** `x-kubernetes-preserve-unknown-fields` on `resources`, `tolerations`, `transports` and `status` (`crds/voiceagent-crd.yaml:75,94,157,237`).
- **What's missing:** no `maxLength`, `maxItems` or `pattern` bounds, no `x-kubernetes-list-type: map` on `env`, and no conditions schema.

**C14. Mutable image references by default.**
- **What's wrong:**
  - All digests are empty.
  - The production guard only rejects `dev`/`latest` on first-party images.
  - Third-party images are unqualified Docker Hub tags (`values.yaml:362,387,437,483,509`); `valkey:9.2-alpine` floats.
  - Dockerfile bases are tag-only.
- **Fix:** pin `@sha256` digests and let Renovate bump them.

**C15. No scheduling resilience.**
- **What's wrong:**
  - No topologySpreadConstraints, affinity or priorityClassName anywhere.
  - Gateway, operator and dashboard expose no nodeSelector or tolerations values.
  - LiveKit uses `hostNetwork` with configurable replicas but no anti-affinity, so pods can collide on ports.

**C16. The active-agents PDB `maxUnavailable: 0` defaults to on** (`pdb.yaml:27`), which blocks node drains and cluster upgrades while calls are live.

### Low

- **Operator:** `on_agent_delete` pops `_reconcile_locks` while a reconcile may still hold it (`operator/main.py:721`).
- **Runner:**
  - `_run_session_wrapper` swallows `CancelledError` (`server.py:701`).
  - Timeline flush failures are logged only at DEBUG (`timeline.py:281-295`).
  - `recorder._pcm.clear()` reaches into a private attribute (`server.py:751`).
- **Example bot:** fire-and-forget `loop.create_task(...)` with no kept reference (`bot.py:275,388,452`).
- **S3 SigV4:** the hand-written signing doesn't send `x-amz-security-token`, so IRSA and STS credentials can't be used (`recording_storage.py:281-330`).
- **Analytics:** parses up to 5000 JSON rows on the event loop. The p95 and token totals cover that window only, while counts cover every row (`db.py:1252`).
- **`delete_project`:** scans every user and key row, and its `json.loads` has no guard (`db.py:955,961`).
- **`get_project_by_org`:** matches `name OR namespace`, so a cross-column collision makes `scalar_one_or_none` raise and the request return 500 (`db.py:933-940`, unconfirmed at runtime).
- **Providers configure** (`providers.py:410-424`):
  - The secret is written before the agent 404 and permission checks.
  - `PermissionError` and K8s 422 return 500.
  - Key names are not validated.
- **`_build_org_quota_response`:** swallows K8s errors and reports `agent_count=0`.
- **Audit log:**
  - Append-only by convention only, with no DB-level protection or hash chain.
  - Only successes are recorded.
  - Export is capped at the newest 10k rows with no cursor.
  - There is no namespace column, so tenants can't see their own trail.
  - CSV formula neutralisation is correct.
- **SCIM:**
  - `count>200` or `startIndex=0` returns FastAPI's 422; RFC 7644 says to clamp the values.
  - externalId is lower-cased, though RFC 7643 makes it case-exact.
  - DELETE is a hard delete.
  - List exposes system_admin and local accounts.
- **Helm:**
  - The agents Namespace lacks `helm.sh/resource-policy: keep`, so uninstall deletes tenant data.
  - `fullname` is the release name only, with no `nameOverride` or `fullnameOverride` and no standard `helm.sh/chart` or `app.kubernetes.io/*` labels.
  - Secrets are memoised by mutating `.Values.global`.
  - There is no `values.schema.json` or `NOTES.txt`.
- **Nonce TTL:** the comment says a 120s skew window; the actual default is 60s.

---

## 4. Design and maintainability anti-patterns

- **God modules and handlers:**
  - Modules: `db.py` 2.4k lines, `routes/public.py` 2.1k, `routes/private.py` 1.75k, CLI `main.py` 2k, `runner/server.py` 1.2k, example `bot.py` 1.1k.
  - Handlers: `_start_agent_session` 292 lines, `handle_livekit_webhook_request` 274, `execute_outbound_dial` 337.
- **A new HTTP client for every call:**
  - The session proxy (`public.py:287,1803`), LiveKit Twirp (`livekit.py:199`), webhooks and S3 all create their own client, so there is no connection reuse on hot paths.
  - `SafeAsyncHTTPTransport` (`ssrf.py:219-225`) overwrites the private `_pool`.
  - Use shared clients on `GatewayContext`, closed in lifespan.
- **Duplication:**
  - The body-limit reader exists in both `internal.py:49` and `public.py:783`, and `internal.py` imports from `routes/public.py`.
  - The SCIM auth preamble and `default_ns` calculation are repeated in every handler; use one dependency.
  - The provider catalog has two sources of truth (`_PROVIDER_BY_ID` at import versus re-parsing per request).
- **Startup cost:** a scrypt hash is computed at import (`routes/auth.py:55`).
- **CLI:**
  - Global state is set in a callback (`main.py:258`).
  - Untyped `getattr(httpx, method)` calls with no shared `Client` (`:428`).
  - `deploy` fetches, modifies and POSTs back with no version check (`:968-1040`), so concurrent deploys overwrite each other.
  - `dev` checks for runner functions with `getattr` (`:893-916`) even though they are in the same repo.
- **Dashboard:**
  - **Very large components:**
    - `Agents.tsx` (133–2178) has 64 `useState` calls; `openNewDrawer` resets about 30 setters.
    - `Playground.tsx` (235–2321) has 27 state hooks and 32 refs. `handleConnect` (~895–1428) inlines four transports.
    - Fix: hold the Agents form in `useReducer` or react-hook-form, and give the Playground one adapter per transport behind a `useVoiceSession` hook, with the audio helpers in `lib/audio.ts`.
  - **Data fetching** is hand-rolled about 10 times with separate AbortController and request-id guards; the shared `useResource` is used by only 3 pages. `listUsers`, `listApiKeys` and `listWebhooks` (`client.ts:784,846,868`) ignore `signal`. There is no caching and a 4s polling loop. Adopt TanStack Query.
  - **Errors are matched on strings:** `useClusterData.ts:78` checks `"401:"` and `Sip.tsx:189` checks `"404:"`/`"501:"`. Throw an `ApiError` carrying `status` and branch on it.
  - **Routing and state:**
    - Routing is hand-written (`routing.ts`), and `App.tsx:171-200` re-binds `popstate` on every change.
    - Props are drilled (`App.tsx:467-530`).
    - The namespace lives in two places, a module-level variable (`client.ts:678`) and React state.
    - Fix: React Router v7 or TanStack Router plus a `TenantContext`.
  - **Bundle:** no code splitting, so everything ships in one 1.2 MB chunk (308 KB gzipped). Lazy-load the Playground and livekit-client.
  - **Minor:** `authHeaders(_isPublic)` has a dead parameter and sends `Content-Type` on GETs. The ErrorBoundary has no `componentDidCatch`, and there are no route-level boundaries.

---

## 5. Tooling and test-suite findings

- **No ESLint and no frontend tests; CI only builds.**
  - `ci.yml:103-106` runs only the build.
  - Four `eslint-disable react-hooks/exhaustive-deps` comments silence a rule that never runs (`useResource.ts:52`, `Agents.tsx:329`, `Playground.tsx:344`, `AgentRevisionsDrawer.tsx:157`). The `Playground.tsx:344` effect is missing `connected` and `handleDisconnect` from its deps.
  - Fix: add eslint with react-hooks, vitest and Testing Library.
- **Missing rejection tests for inbound webhooks.**
  - `verify_livekit_webhook_jwt` (`transports/livekit.py:124-165`) and `_verify_twilio_http_signature` (`public.py:147`) are only tested with valid signatures.
  - Add a parametrized table: tampered body, wrong secret, wrong issuer, expired `exp`, missing sha256 and a bad Twilio signature, each expecting 401 and no pod claimed.
- **No concurrency tests.**
  - No test races N claimers against one warm pod.
  - The Postgres `SKIP LOCKED` webhook claim (`db.py:1137-1160`) is only tested on SQLite.
  - Add an `asyncio.gather` claim test and a Postgres-marked (testcontainers) test.
- **Process-named test files with multi-concern tests.**
  - Files: `test_security_audit_fixes.py`, `test_uncovered_routes_and_workflows.py`, `test_architectural_hardening.py`, `test_tier1_voice_features.py`.
  - Some tests are over 150 lines with numbered steps, and comments cite audit IDs.
  - Regroup by behaviour and use parametrize.
- **Sleep-based tests:** `test_tier1_voice_features.py:404,428`, `test_runner_drain_and_operator_leader.py:93-102` and `test_gateway_runner_e2e.py:157`. Replace with polling under `asyncio.wait_for`, or with event hooks.
- **String and regex assertions on config text:**
  - `test_lifecycle_scoping_and_nginx.py:140-170` regex-parses nginx `location` blocks.
  - `test_chart_security.py:598-607` regex-splits Dockerfile stages.
  - Use `nginx -t` (or crossplane) and hadolint instead.
  - The Helm tests render real YAML and are fine.
- **`live_server` fixture** (`conftest.py:519-522`): returns the port even if the server never starts, and `_free_port` has a TOCTOU race.
- **Duplicated SIGTERM harness:** about 60 lines copied between `test_architectural_hardening.py:375-450` and `unit/test_runner_drain_and_operator_leader.py:31-105`. Make it a fixture.
- **Tooling:** no `pytest-timeout`, no coverage in CI (`ci.yml:40`), and kind E2E is not in CI.

---

## 6. Done well

- **Pod hardening:**
  - runAsNonRoot, seccomp RuntimeDefault, drop ALL capabilities, readOnlyRootFilesystem with sized emptyDirs.
  - Resources and probes on every pod.
  - `automountServiceAccountToken: false` for tenant pods.
  - Tenant namespaces get PSA restricted, ResourceQuota and LimitRange.
- **RBAC:**
  - Cluster-scope roles are mostly read-only, and `bind` is limited by resourceNames.
  - A GA v1 ValidatingAdmissionPolicy with precise CEL restricts where the gateway can bind.
- **Secrets:**
  - All wired through `secretKeyRef`, and memoised with `lookup` so they are never rotated on upgrade.
  - `clientSideRender` plus `productionGuard` refuse GitOps renders that would rotate secrets.
- **Python Dockerfile:** two-phase `uv sync --locked --no-dev`, root-owned read-only `/app`, UID 10001, and tini as PID 1.
- **SAML:** parsed with defusedxml first, signature checked with signxml, and values read only from the signed element. InResponseTo is bound to the browser and single-use, assertions have replay protection, and signature algorithms are pinned. `_safe_relay_state` is sound.
- **SSRF:** checked at connect time against the vetted IP (closes DNS rebinding), with redirects and `trust_env` off. Webhooks are checked at creation and on every delivery.
- **Session proxy responses:** headers are allowlisted, there is a sandbox CSP, non-allowlisted types become downloads, and `Location` is rewritten.
- **Session cookie and CSRF:**
  - The cookie is HttpOnly, Secure, SameSite=Lax, with the `__Host-` prefix.
  - Logout invalidates on the server (jti deny-list). The user row and credential fingerprint are re-checked on every request, so deactivation takes effect immediately.
  - CSRF uses `Sec-Fetch-Site` with an `Origin` fallback and a strict JSON content type.
- **SSO account matching and API keys:** returning users are matched by subject, and an email collision returns 409. API keys cannot be minted above the creator's role and are re-checked against the owner on every use.
- **Internal pod callbacks:**
  - A callback token bound to both session and pod, signed with a key no runner holds.
  - On top of that, a per-pod derived v2 HMAC over method, path, timestamp, nonce and body hash.
  - The nonce is stored only after the signature verifies. Comparisons are constant-time and the body is capped while streaming.
  - `/internal` is not publicly routed.
- **Webhook and provider secrets:** the webhook signature is HMAC-SHA256 over `ts.body`. The webhook secret is only returned at creation. Provider-secret writes are limited to labelled secrets, values are never returned, and audit records only key names.
- **Operator ownership:** pods are owned by ownerReference uid. Warm-pool claims use atomic Redis Lua scripts, and webhook claiming uses `FOR UPDATE SKIP LOCKED`.
- **Runner drain:** a custom uvicorn server keeps sockets open during SIGTERM drain, and a second signal forces exit.
- **Dashboard:**
  - Cookie-only auth, with `credentials: "omit"` sent to the session proxy.
  - No `dangerouslySetInnerHTML`, and strict TypeScript with no `any`.
  - Accessible dialogs: focus trap, Escape, focus restore and `aria-modal`.
- **Tests:** real fakes (`InMemoryK8s`, fakeredis, SQLite) rather than mock-only assertions. Internal-callback rejection tests are thorough, and the e2e suite is cleanly gated.

---

## 7. Suggested fix order

1. S1 session-token transfer toll fraud
2. S2 `*` scope kept on demotion
3. S3 project deletion data carry-over
4. S6/S7 telephony WebSocket auth (Twilio replay, credentials in query string)
5. C1 broken example bot and CLI template, plus a `pipecat-ai<2` pin
6. S4 NetworkPolicy default-deny and egress lockdown
7. S5 CI: SHA-pinned and updated actions, Dependabot, image scan, signing
8. C2 unique constraints for revision and event numbering
9. S9/S10 SCIM token scope and PATCH correctness
10. Dashboard ESLint and tests, plus webhook rejection and concurrency tests
