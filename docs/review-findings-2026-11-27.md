# Voiceplane review findings: combined and corrected list

- **Date:** 2026-11-27
- **Sources:**
  - `docs/concurrency-review-2026-11-26.md` (cited as **C:**).
  - `docs/scalability-review-2026-11-26.md` (cited as **S:**).
  - Every finding was re-checked against commit `d374d6c`. Duplicates between the two reviews are merged into one task, and the descriptions and severities include the corrections from that check.
  - Items marked **(still present: Cn/Sn)** come from `docs/code-review-2026-11-25.md`.
- **Severity:**
  - **Critical:** cross-tenant data exposure, or an outage of the whole platform under normal operation.
  - **High:** live calls dropped or misrouted, silent data loss, or a hard scaling ceiling likely to be hit at the target scale.
  - **Medium:** wrong behaviour in a realistic edge case, a resource leak, or a scaling cost that grows with tenants or traffic.
  - **Low:** a narrow race, hardening, or maintainability.
- **Not covered:** host-network node-address discovery (then uncommitted on `operator-node-address-discovery`, since merged into `main`), except where it is listed in [§12](#12-uncommitted-host-network-work).

## Summary

| Severity | Count |
|---|---|
| Critical | 1 |
| High | 20 |
| Medium | 47 |
| Low | 42 |
| **Total** | **110** |

**Fix first:**
1. SEC-1, the cross-tenant dispatch rule.
2. POD-1, POD-2 and POD-3: calls routed to dead or stuck pods.
3. OPS-1 and OPS-2: calls dropped on rollout, and the GitOps Postgres password.
4. SPEC-1, lost spec updates and the stripped finalizer.
5. OPR-1 and OPR-2: the operator's apiserver amplification.
6. RES-1 and RES-2: timeouts, and readiness coupled to dependencies.
7. DB-1 to DB-4: Postgres on the call hot path.

## Fix status (2026-11-28)

All Critical, High and Medium tasks were worked on and merged into `main` (see [`docs/review-findings-2026-11-28.md`](review-findings-2026-11-28.md) for the subsequent follow-up review).

- **Done:** the failure described in the row is removed.
- **Partial:** the failure is removed or bounded, but part of the suggested fix is deferred. The deferred part is named.

Regression tests are in `tests/unit/test_review_fixes_2026_11_27.py` (gateway), `test_review_fixes_db.py`, `test_review_fixes_operator.py`, `test_review_fixes_runner.py` and `test_review_fixes_chart.py`, plus new dashboard tests under `dashboard/src`.

| ID | Sev | Status | Deferred part / note |
|---|---|---|---|
| SEC-1 | Critical | Done | — |
| POD-1 | High | Done | — |
| POD-2 | High | Done | Operator writes are now ordered and conditional. The gateway's WARM↔ACTIVE label writes are still unconditional; the claim Lua script is the lock. |
| POD-3 | High | Done | — |
| SPEC-1 | High | Done | Field-scoped mutators, plus `expectedGeneration` on whole-spec writes (API, CLI, dashboard drawer). Metadata and finalizers are preserved. |
| RES-1 | High | Done | — |
| RES-2 | High | Done | — |
| RES-3 | High | Done | — |
| RES-4 | High | Partial | Sizing and `maxmemory`/`noeviction` are done. Deferred: HA Valkey, a separate LiveKit Redis, and Cluster-safe keys (a key rename would break mixed-version rollouts). |
| OPR-1 | High | Partial | The server-side pod label selector and paged initial LIST are done. Deferred: namespace scoping. |
| OPR-2 | High | Partial | Reconciles are coalesced (dirty flags, worker pool, spec cache, Redis diff, 60 s timer). The pod LIST per pass is kept, so a lagging watch cache can't overshoot `maxAgents`. |
| OPR-3 | High | Done | — |
| DB-1 | High | Partial | A monthly usage rollup table is used. It can undercount for up to an hour during a rollout. |
| DB-2 | High | Done | — |
| DB-3 | High | Done | — |
| DB-4 | High | Partial | Batched deletes and a time-bounded sweep are done. Deferred: partitioning. |
| DB-5 | High | Partial | Namespace column, indexes, keyset paging and streaming filtered export are done. Not every `record_audit` caller passes `namespace=` yet. |
| DB-6 | High | Partial | Exact SQL scope filter and paging, with no truncation. Deferred: a `user_namespaces` join table, so the scope filter can't use an index. |
| OPS-1 | High | Done | preStop drain (`python -m voiceplane_gateway.drain`), 600 s grace period, `maxUnavailable: 0`. |
| OPS-2 | High | Done | — |
| RUN-1 | High | Done | Also fixes bot audio being recorded twice. |
| SEC-2 | Medium | Done | — |
| SEC-3 | Medium | Done | — |
| SEC-4 | Medium | Done | — |
| POD-4 | Medium | Done | — |
| POD-5 | Medium | Done | A failed release is queued in Redis and retried by the reaper. |
| POD-6 | Medium | Partial | A pod that was never activated goes back to the warm pool instead of being terminated. Deferred: splitting each transport into `validate()`/`provision()`. |
| POD-7 | Medium | Done | — |
| POD-8 | Medium | Done | — |
| POD-9 | Medium | Done | Fields count in the revision hash only when non-default, so existing hashes don't change. |
| SPEC-2 | Medium | Partial | The previous code is restored when the CR write fails. Deferred: content-addressed ConfigMaps. Two concurrent uploads can still pair one upload's code with the other's SHA. |
| SPEC-3 | Medium | Done | New canary name `voiceplane-code--<agent>-canary`. Legacy names are still read. Deletes and overwrites check the agent label. Upgrade the operator before the gateway. |
| SPEC-4 | Medium | Done | Atomic Redis reservation, seeded from the DB. |
| ERR-1 | Medium | Done | — |
| ERR-2 | Medium | Partial | Bookkeeping is best-effort. Deferred: an `Idempotency-Key` on dial-out and start. |
| ERR-3 | Medium | Done | — |
| ERR-4 | Medium | Done | — |
| ERR-5 | Medium | Done | Global `ApiException` and upstream `httpx` handlers. |
| ERR-6 | Medium | Partial | Objects are deleted before rows. Deferred: S3 `DeleteObjects` batching. |
| ERR-7 | Medium | Done | — |
| RES-5 | Medium | Partial | Pool settings and chart values are done. Deferred: PgBouncer and an HA Postgres requirement. |
| RES-6 | Medium | Done | — |
| OPR-4 | Medium | Partial | Concurrent capped creates. The lock is not released between batches. |
| OPR-5 | Medium | Done | — |
| OPR-6 | Medium | Partial | Resume is staggered. Deferred: making 2 operator replicas the chart default. |
| GW-1 | Medium | Done | A 2 s per-replica cache, invalidated by this replica's writes. Not an informer. |
| GW-2 | Medium | Partial | Shared pooled client for runner traffic. LiveKit, Daily, S3 and webhooks still create a client per call. |
| GW-3 | Medium | Partial | At most 8 recordings are buffered per replica. Deferred: streaming or presigned uploads. |
| GW-4 | Medium | Done | `pre-upgrade` migrations Job, and the RBAC repair runs in the background under a lock. Verified on a real kind upgrade from the pre-fix release (2026-11-28): the Job ran `0009 -> 0010` in 7 s before any new gateway pod started, then was deleted. |
| GW-5 | Medium | Done | — |
| GW-6 | Medium | Partial | Concurrency pool with per-endpoint caps. Deferred: circuit breakers, fairness, `LISTEN/NOTIFY`. |
| DB-7 | Medium | Done | — |
| DB-8 | Medium | Partial | DB-backed lists are paged. `/v1/agents`, `/v1/pods` and `/v1/secrets` are not. |
| UI-1 | Medium | Partial | Per-page polling and idle back-off; overview cached for 3 s; bounded namespace fan-out. Deferred: informer caches and SSE. |
| UI-2 | Medium | Done | Browser-tested (`dashboard/e2e/playground-fixes.spec.ts`): the pre-fix dashboard leaks a second live mic track, the fixed one does not. |
| UI-3 | Medium | Done | Browser-tested (`playground-fixes.spec.ts`): the page polls `GET /v1/sessions/{id}` and hangs up when the session is stopped elsewhere; it fails on the pre-fix dashboard. |
| UI-4 | Medium | Done | Server `search` and `before` params added. |
| OPS-3 | Medium | Partial | HAProxy name fixed, `nameOverride` pinned, selector tests added. `fullnameOverride` not pinned, because the subcharts don't template it. |
| OPS-4 | Medium | Done | Valkey (and its HAProxy and Sentinel — Sentinel added in the 2026-11-28 follow-up) and livekit-server pods carry a digest of their start-up credential (`voiceplane.io/credentials-digest`, set by `templates/subchart-values/.../server-credential-annotations.yaml`), so a rotation restarts them in the same upgrade; NOTES says which ones restarted. Verified on kind with SIP and Egress, 2026-11-28: `helm upgrade --reuse-values --wait` finished in 8 s (no-op, nothing restarted), 30 s (Redis only), 22 s (LiveKit secret only) and 31 s (both), with no crash loops, `/readyz` ready, and Valkey refusing the old password. Before the fix the same upgrade hung on WRONGPASS until its timeout. The first upgrade to this chart version restarts both servers once. |
| OPS-5 | Medium | Done | — |
| OPS-6 | Medium | Done | **Upgrades with productionGuard and NetworkPolicies now need `networkPolicy.apiServerCidrs`.** |
| OPS-7 | Medium | Done | Deferred: an HPA on the active-WebSocket count. |
| OPS-8 | Medium | Done | Docs, plus tenant namespaces now follow `pdb.activeAgents.enabled`. |
| OPS-9 | Medium | Partial | Docs only. Deferred: per-plan quotas and a `maxAgents` vs quota check. |
| OPS-10 | Medium | Done | — |
| OPS-11 | Medium | Done | — |
| HN-1 | Medium | Done | — |
| HN-2 | Medium | Partial | Paged, diffed and parallel. Deferred: a node watch, and ipBlocks that grow with node count. |

**Low items fixed in passing:**
- Done: POD-11, POD-12, POD-13, HN-3, ERR-8, ERR-10, SPEC-6, UI-6.
- Partial: POD-10, UI-5.

**Deployment notes:**
- Upgrade the operator before the gateway (SPEC-3).
- Agents with a non-default `reusePolicy`, `drainGracePeriodSeconds` or `transports` roll once (POD-9).
- Every chart pod restarts once, because the chart-version labels were removed (OPS-5).
- Migration `0010_scaling_usage_leases` is additive.

---

## 1. Security and tenant isolation

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| SEC-1 | Match LiveKit dispatch rules only on `sip.ruleID`, for SIP participants only. Require the rule's namespace to match the room's. Validate `roomPrefix` on create (for example `sip-<ns>-`). Cache the rule list with a short TTL. | When a `participant_joined` carries no agent metadata, the handler takes the first rule in **any** tenant whose `roomPrefix` matches the room name. Tenant B creates a rule with `roomPrefix="acme_"`, and B's bot is then minted a token for acme's web rooms (`public.py:890-939`). The preconditions are easy: B needs one inbound trunk of its own, and the room must be on the platform LiveKit server. Every join without agent metadata (bots and web users) also costs a `ListSIPDispatchRule` RPC, and a LiveKit error is turned into a silent 200. | **Critical** | C:R1, S:M3 |
| SEC-2 | Parse the CSRF cookie with `starlette.requests.cookie_parser`, and add a regression test for `x=a"b; __Host-voiceplane_session=tok`. | `SimpleCookie` silently stops parsing at a malformed cookie (reproduced), so the middleware sees no session cookie and skips the Origin check, while auth still finds the cookie. A same-site page can then make body-less POSTs authenticated as the user. A CORS preflight still blocks JSON bodies and PUT, PATCH and DELETE. | Medium | C:G3 |
| SEC-3 | Redact the Metered TURN API key from logs. Attach the redaction filter to the `voiceplane_gateway.*` loggers, or move the key out of the URL. | The key is in the query string (`smallwebrtc.py:206`), `raise_for_status()` puts the URL in the error message, and `:328` logs it. The redaction filter covers only `uvicorn.*`. | Medium | C:R7 |
| SEC-4 | Stop falling back to the platform LiveKit server when `get_agent` fails. Raise instead. | `livekit.py:552-554` returns the platform client on any error, so a Kubernetes blip sends room deletion, transfer or recording to the wrong server. The comment at `:556` says the opposite. | Medium | C:R7 |
| SEC-5 | Consume the telephony webhook token only after the scope and agent checks pass, and require `jti`. | A transient Kubernetes 5xx burns the token, so the carrier's retry gets 401 and the call drops. `jti`-less tokens are accepted as reusable. This is only theoretical today, because minting always sets `jti`. | Low | C:R7 |
| SEC-6 | Refuse to start when tenant-isolation JSON is malformed: validate it with pydantic at startup and add it to `security_problems()`. | A parse failure returns `None`, which means "no quota": tenants get no ResourceQuota or LimitRange, with no warning. The chart writes these variables with `toJson`, so only environment variables set by hand are at risk. | Low | C:G5 |
| SEC-7 | Enforce the 512 KB limit before `await request.body()` in SAML ACS. | The whole body is read before the size check (`auth.py:430`). **(still present)** | Low | C:R7 |
| SEC-8 | Remove upstream exception text from HTTP responses. | `f"…: {exc}"` still appears in about 17 places in `public.py` and `private.py`. **(still present: S15)** | Low | C:R7 |
| SEC-9 | Add `keep-alive`, `te`, `upgrade`, `proxy-authorization` and `trailer` to the proxy's stripped-header list. | The proxy forwards hop-by-hop headers (`public.py:105-124`). **(still present: C5)** | Low | C:R7 |
| SEC-10 | Key the telephony rate limit per tenant as well as per carrier IP. | One tenant's traffic can rate-limit every other tenant on the same carrier (`public.py:1987-1992`). | Low | C:R7 |
| SEC-11 | Persist a per-user `sessions_revoked_at` in the DB. | Revocation lives only in Redis, so a Valkey restart without persistence re-validates logged-out tokens. Deprovisioned users stay blocked by the DB `is_active` check. | Low | C:G8 |

## 2. Pod state, warm pool and session lifecycle

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| POD-1 | Make `patch_pod_state` raise on non-404 errors, or return a bool, so the claim rolls back. | A 429 or 5xx during claim is swallowed (`k8s_client.py:498-502`), and the claim "succeeds" with the label still `warm`. The gateway reaper later kills the **live** call (`orphaned_pod_state_warm`), and the operator may hand the pod out a second time. Network errors and cancellation still reach the rollback; `ApiException` does not. | High | C:G2 |
| POD-2 | Add a shared conditional `transition_pod_state(pod, expected, new)` helper, using a JSON-patch `test` or `resourceVersion`. Have the operator patch the WARM label **before** it registers the pod in Redis and publishes. | Two writers patch the state label blindly. The operator registers a pod as warm and publishes before it patches WARM (`operator/main.py:340-358`). A gateway can claim the pod and patch ACTIVE in between, and the operator then overwrites it with WARM on a pod in a live call. The gateway reaper kills that call within 90–150 s. | High | C:X1 |
| POD-3 | Always reset the runner state and set `_active_session_done` in an inner `try/finally`. Truncate `exit_reason` to about 1,000 characters and build the completion payload inside the `try`. Wait on the done event instead of a fixed 0.5 s. | (a) A bot that dies with a long error message raises `ValidationError` (`max_length=1024`) inside the `finally`, so there is no completion callback, no recording and no state reset. (b) `/stop` cancels the task while it is in `finally`, and on a Cooldown pod that leaves it ACTIVE with readiness 200, so every later `/activate` gets 409. Drain and SIGTERM paths lose only the callback and the recording. | High | C:N1 |
| POD-4 | Have `_reconcile_track` remove pods it deletes from `pods_to_sync_warm_redis`. Add a unit test that the two lists are disjoint. | On scale-down the operator re-registers a warm pod in Redis just before deleting it. If the pod is gone before the next reconcile, the ghost entry stays in the warm set with no TTL, and claims hit a dead pod. This happens once per scale-down, not on every pass. | Medium | C:O1 |
| POD-5 | Isolate each step of the `finish_session` tail, fall back to `ReusePolicy.NEVER` when `get_agent` fails, and add a `finishing` state that the reaper retries. Return a distinct value when CAS attempts run out. | After the row is marked `completed`, an exception in `get_session_pod`, `get_agent`, `release_pod` or the Redis or room deletes skips everything after it, and no retry is possible. Tokens survive until their TTL, rooms aren't deleted and no `session.completed` webhook is sent. Under the default Never policy the pod itself still exits. | Medium | C:G1 |
| POD-6 | Validate the transport before claiming: split it into `validate()` and `provision()`. On a failure before activation, release the pod back to the warm pool. | Prepare runs after `claim_pod` (`public.py:501` vs `:577`), and the rollback terminates the pod. Two starts with the same LiveKit room name, or a script sending bad names at 120/min, destroy warm pods and push real users onto cold starts. | Medium | C:R2 |
| POD-7 | Keep the runner's HTTP status in a typed error, and retry activation only on connect errors or 409/503. | Every runner failure maps to 502, so the 409 branch is dead code. A deterministic 400 or 422 is retried on a second pod, and the first is terminated. A timeout where `/activate` actually landed can activate the same session on two pods. | Medium | C:R3 |
| POD-8 | Abort the telephony WebSocket start when the carrier hangs up during the handshake. Call `finish_session` when the pod-side connect fails. | A hang-up mid-handshake still claims and activates a pod, and counts against quota and usage. This applies to the query-token and Bearer paths, not to Twilio's deferred-token path. A pod-connect failure leaves the session `active`. | Medium | C:R5 |
| POD-9 | Include all of `transports`, `reusePolicy` and `drainGracePeriodSeconds` in the revision hash. | The hash (`crd.py:296-318`) leaves out `transports` entirely, although its docstring says it is included, while `pod_builder` mounts the transport `secretRef`s. Changing these doesn't roll pods, and switching Never to Cooldown leaves pods that exit by themselves and become ghost warm entries. **(still present: C9)** | Medium | C:O6 |
| POD-10 | Reset the runner state before notifying the gateway of completion. | The gateway re-registers a Cooldown pod as warm before the runner flips to WARM, so a claim in that window gets 409. The window is small. | Low | C:N2 |
| POD-11 | In the SmallWebRTC `_on_connection` callback, return unless `_active_request is req`. | A late callback from session A's in-flight offer can start A's bot after B is activated, and A's `finally` then ends B. The window is narrow. | Low | C:N3 |
| POD-12 | Only rehydrate the Redis active set when Redis looks wiped (for example, a missing sentinel key). | Rehydrating from a stale LIST can put a released pod back with an old owner key. The pool drop-out heals itself; a stale session-routing key lingers for about an hour. | Low | C:X1 |
| POD-13 | Make the operator's DRAINING patch conditional (covered by POD-2). | On Cooldown agents an idle pod can be marked DRAINING after the gateway released it, holding a `maxAgents` slot until `exceeded_session` caps it. | Low | C:X1 |
| POD-14 | Bind `/stop` to a session ID, and set `_force_stop` under the lock. | A delayed `/stop` ends whatever session is current (`server.py:550-555`). | Low | C:N6 |
| POD-15 | Make the demand `INCR` and `EXPIRE` one Lua script. | A hard crash between the two leaves a counter with no TTL, and the operator then sees permanent demand. Cancellation is already handled by `finally`. | Low | C:G8 |
| POD-16 | Add about 30 s of headroom between the drain grace and `terminationGracePeriodSeconds`. | Force-stop, upload and completion race SIGKILL. **(still present: C10)** | Low | C:N6 |

## 3. Agent spec writes and data consistency

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| SPEC-1 | Replace whole-object `upsert_agent` with a mutator closure re-applied on each 409 retry, or merge-patch or server-side apply on `spec` only. For human whole-spec edits (CLI `deploy`, dashboard drawer), check `metadata.generation`. | `upsert_agent` re-reads `resourceVersion` just before replacing, so every stale read-modify-write wins. Concurrent scale and canary, a secret roll during a deploy, or a canary abort during a CLI deploy silently revert each other. The PUT also replaces `metadata`, which strips kopf's annotations and the finalizer that its timer requires, so a delete in that window can skip cleanup. | High | C:X2 |
| SPEC-2 | Use content-addressed code ConfigMaps (`…-<sha[:12]>`): write the ConfigMap, then point the CR at it, then garbage-collect old ones. | The ConfigMap is written before the CR. If the CR write fails, restarts on the old revision run the new code. Concurrent uploads can pair A's code with B's SHA. | Medium | C:R4 |
| SPEC-3 | Change the ConfigMap naming so `foo`'s canary can't collide with an agent called `foo-canary`. | `voiceplane-code-foo-canary` is both. The upsert checks only `managed-by`, so deploying `foo-canary` overwrites `foo`'s canary `bot.py`. | Medium | C:O5 |
| SPEC-4 | Reserve session quota atomically: a Redis Lua INCR-if-below-limit released on finish and rollback, or `SELECT … FOR UPDATE` on the quota row. | The concurrent-session count is read, and the session row is inserted only after claim and prepare. Ten starts during a cold start all see 4/5 and all succeed. The `maxAgents` check works the same way. | Medium | C:X5, S:P2 |
| SPEC-5 | Append to `egressIds` inside the metadata CAS loop, and route `update_session_pod` through the CAS too. | Two concurrent recording starts each write a one-element list, and the lost egress can never be stopped. | Low | C:X7 |
| SPEC-6 | In the CLI, fail loudly on a 200 response that isn't JSON. | `_try_fetch_existing_agent_spec` returns `None`, so `deploy` posts a spec built only from the TOML, which contradicts its docstring. | Low | C:X2 |

## 4. Error handling and cleanup

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| ERR-1 | Move token minting and `redis.set` inside the rollback `try`. Use `try/finally` or `except BaseException` for rollbacks. Order the inbound SIP rollback so `release_pod` always runs. | A Redis error after `claim_pod` leaks the claimed pod. In the SIP rollback a failing `delete_session` skips `release_pod`, and a `CancelledError` skips the rollback entirely. **(still present: C4)** | Medium | C:X3 |
| ERR-2 | Make post-commit bookkeeping best-effort (`record_audit`, `update_session_metadata`, `emit_event`), and accept an `Idempotency-Key` on dial-out and start. | A DB blip after the PSTN `POST /Calls` returns 500, the client retries, and the callee gets two calls. An `emit_event` failure turns a 429 into a 500. | Medium | C:X6 |
| ERR-3 | Isolate each agent in `roll_agents_using_secret`, and report partial failure. | The first failure stops the roll for every later agent, and the route returns 500 although the secret was already written. | Medium | C:X3 |
| ERR-4 | Handle errors per pod in the operator instead of aborting the pass. | One pod's 403, 409 or 422 under `ignore_404` aborts deletes and creates for every other pod, on every pass. | Medium | C:X3 |
| ERR-5 | Add one `ApiException` handler: 409→409, 422→400, 403→403, anything else→502. Wrap Daily and SmallWebRTC provisioner errors as 502. Align `providers.py`'s mapping with `private.py`, and check the agent exists before writing the secret. | Kubernetes errors such as a CEL rejection surface as 500. The routes map the same errors differently (403 vs 500, 409 vs 500). | Medium | C:R6 |
| ERR-6 | Delete recording objects before their rows, or mark rows `pending_delete`. Use batched `DeleteObjects` (1,000 per call) or an S3 lifecycle rule. | Rows are deleted and committed first, so an S3 outage during the sweep orphans every expired object permanently. The serial per-object deletes can also overrun the lock. **(still present: C3)** | Medium | C:G6, S:P6 |
| ERR-7 | Fence webhook deliveries with a `lease_token`, and compute `attempts = attempts + 1` in SQL. Have manual retry re-queue the row. Add an `X-Voiceplane-Delivery-Id` header. | A delivery that outlives its lease (for example, a DNS stall) is delivered twice, and one increment is lost. Manual retry POSTs directly and races the worker. Receivers can't remove duplicates. | Medium | C:G4 |
| ERR-8 | Validate `VoiceAgentSpec` and mark an invalid CR as failed instead of retrying it. Invalidate the status cache when a PATCH fails and on leadership change. | An invalid CR is retried forever, and a failed status PATCH freezes a wrong cached status. **(still present: C7, C8)** | Low | C:O6 |
| ERR-9 | Clean up revision rows in `delete_agent` even when the CR is already gone. | A retry gets 404 and skips them. ConfigMaps are fine, because they have ownerReferences. | Low | C:X3 |
| ERR-10 | Use `AsyncExitStack` in the gateway lifespan. | A failing step skips closing Redis, Kubernetes and the DB. In practice this only matters for `init_db` at startup. | Low | C:X3 |
| ERR-11 | Bound leader passes with `asyncio.timeout(ttl)`, or renew the lease while working. | Retention (3540 s) and the reaper (55 s) use fixed-TTL locks. An overrun overlaps another replica's pass, but only the list queries are repeated, because `finish_session` stops early on duplicates. | Low | C:G7, S:P6 |
| ERR-12 | Log timeline flush failures above DEBUG. | Lost timeline batches are invisible. **(still present)** | Low | C:N6 |

## 5. Timeouts, dependencies and readiness

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| RES-1 | Add timeouts everywhere: `_request_timeout` or `asyncio.timeout` on Kubernetes calls; `socket_timeout`, `socket_connect_timeout`, `health_check_interval` and `max_connections` on Redis; a timeout on `reconcile_agent`; a bounded executor or async resolver for SSRF DNS. | kubernetes_asyncio sends no timeout at all, and Redis has none either. A half-open API connection or a stalled Valkey failover hangs session start and the reaper. In the operator it also holds the per-agent lock, and with the new host-network code a global lock too, so all reconciles queue behind it. Blackholed tenant DNS uses up the executor shared with scrypt login. | High | C:X4 |
| RES-2 | Make `/readyz` report local health only (event loop responsive, not draining), and expose dependency health as metrics. | Readiness pings Redis and Postgres, so about 10–15 s of sustained failure (for example, a Valkey Recreate restart or pool exhaustion) takes **every** gateway replica out of the Service at once. | High | S:G6 |
| RES-3 | Use one shared pub/sub subscriber per replica for cold-start waiters, a sized `BlockingConnectionPool`, and a cap on concurrent waiters (503 with `Retry-After`). | Each cold-start waiter holds its own Redis connection for up to 60 s, and the default pool (100) raises instead of waiting. About 100 waiters on one replica produce intermittent Redis errors there: auth, rate limits, claims, readiness. | High | S:G3 |
| RES-4 | Size Valkey for production: HA (Sentinel or managed), several GiB, `maxmemory` at about 75% with `noeviction`, and a separate Redis for LiveKit. Pass all keys through `KEYS[]` with `{ns:agent}` hash tags. | One standalone 256 MiB Valkey with no `maxmemory` serves everything. Nonces, sessions and AOF-rewrite overhead lead to an OOMKill, then readiness fails everywhere (RES-2). The Lua scripts build undeclared key names, so Redis Cluster is impossible. | High | S:R1 |
| RES-5 | Expose DB pool size and overflow as values, put PgBouncer in front, and require external HA Postgres in production. | The default pool (5+10 per replica) against `max_connections=100` runs out at about 7 replicas under burst. `max_connections` can be raised through `extendedConfiguration`, but isn't by default. | Medium | S:P1 |
| RES-6 | Use only the monotonic expiry in leader election, re-check leadership before each mutating step (including the new host-network sync), and use kopf peering or `--standalone`. | The `or wall_expired` term lets a standby with a clock about 10–15 s ahead take over, and in-flight reconciles keep mutating until the old leader's next renew (about 5 s or less). Non-leaders still mark kopf events handled. **(still present: C6)** | Medium | C:O2 |

## 6. Operator scalability

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| OPR-1 | Set `settings.watching.label_selectors[('v1','pods')]` to the managed-by label in `on_startup`. Scope namespaces, and set a chunk size for the initial LIST. | `kopf run -A` with handler `labels=` filters **client-side**, so each operator replica watches every pod in the cluster. The first LIST is unchunked against a 512Mi limit, which is a likely OOM on large clusters. | High | S:O2 |
| OPR-2 | Reconcile from a watch-fed per-agent pod index, coalesce queued events with a per-agent dirty flag, sync warm pods by `SMEMBERS` diff, and raise the timer interval to 60 s or more. | Every pod event and every 15 s timer runs a full GET plus a LIST of all the agent's pods, plus one Redis EVAL per warm pod. Nothing is coalesced, and timers fire together in bursts. At about 1k agents the timer alone is about 67 LIST/s, and call churn multiplies it, which leads to API Priority and Fairness throttling for the whole cluster. **(still present: C11)** | High | S:O1, C:O6 |
| OPR-3 | Have the demand listener only set a per-agent pending flag, consumed by a bounded worker pool. | Each cold-start message runs a full reconcile inline. One slow agent blocks wake-ups for every tenant, and 500 waiters mean 500 sequential reconciles. A lagging subscriber can be disconnected, and the wake-ups are lost. | High | S:O3, C:O4 |
| OPR-4 | Create pods concurrently with a semaphore, cap creates per pass, and release the lock between batches. | Creates run one at a time under the agent lock, so a 500-pod burst holds the lock for 10–25 s. | Medium | S:O5 |
| OPR-5 | Back off per agent when it has recent `Failed` pods, and show the exit reason as a `Degraded` condition. | With `restartPolicy: Never` a crashing bot is deleted and recreated in a tight loop. Its status stays "Scaling", because CrashLoopBackOff can never occur. | Medium | C:O3 |
| OPR-6 | Stagger resume work through the worker pool, and default to 2 replicas with leader election. | `on.resume` fires for every agent at once on restart, and standbys add watch load without throughput. | Medium | S:O4 |
| OPR-7 | Plan for sharding by namespace hash. | A single leader in one Python process is the hard ceiling for the platform once OPR-1 to OPR-3 are fixed. | Low | S:O6 |

## 7. Gateway scalability

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| GW-1 | Keep an informer cache of VoiceAgents (and pods) per replica. | Every `/start`, private route and `finish_session` GETs the VoiceAgent from the apiserver, sharing the 100-connection client with dashboard LISTs. Apiserver slowness becomes call-setup latency. | Medium | S:G1 |
| GW-2 | Keep one long-lived `httpx.AsyncClient` per upstream on `GatewayContext`, and stop overwriting httpx's private `_pool`. | New clients per call (activation, proxy, LiveKit, Daily, runner stop, S3/GCS, webhooks) mean no keep-alive, a TLS handshake per call, and port and conntrack pressure. The `_pool` overwrite breaks on httpx upgrades. | Medium | S:G2, C:X8 |
| GW-3 | Give the runner presigned PUT URLs for recordings, or stream the body to storage. | Uploads of up to 25 MiB are buffered in gateway RAM. A shift-end burst risks OOMKills that drop live WebSocket calls. | Medium | S:G4 |
| GW-4 | Move migrations to a `pre-upgrade` Job (expand/contract, `CONCURRENTLY`), and run the RBAC repair in the background under a lock. | Migrations and a serial RoleBinding repair over every tenant run inside the lifespan, under a 60 s startup probe. A slow migration or 3k+ tenants crash-loop every replica. | Medium | S:G5, C:H3 |
| GW-5 | Page the reaper with a cursor across passes. | It scans the oldest 500 active sessions only. Newer orphans are never examined and inflate `activeSessions`, which feeds false 429s. | Medium | S:G7, C:G8 |
| GW-6 | Process webhook deliveries through a concurrency pool, with per-webhook circuit breakers, round-robin by webhook, and `LISTEN/NOTIFY` across replicas. | A batch of 10 with a `gather` barrier means one tenant's slow endpoint delays everyone, and idle replicas poll the DB every second. | Medium | S:W1 |
| GW-7 | Drop `agent` from histograms or add `namespace`, and replace the per-process `SESSIONS_ACTIVE` gauge with started and completed counters. | About 160k series per replica at 5k agents. Two orgs' agents with the same name share series. The gauge drifts upward across replicas and reads the private `_value`. | Low | S:M1, C:G8 |

## 8. Postgres and data growth

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| DB-1 | Keep per-org active and monthly usage counters (Redis, updated atomically) and reconcile them from Postgres asynchronously. | Each `/start` with a quota runs whole-month COUNT and SUM aggregates over the org's sessions. That is up to millions of rows per start near month end. | High | S:P2 |
| DB-2 | Filter webhooks on `namespace IN (ns,'*')` in SQL, normalise event subscriptions, or cache them per replica. | Every event SELECTs every active webhook of every org and decodes its JSON in Python, at least twice per call. | High | S:P3 |
| DB-3 | Insert timeline events with `ON CONFLICT (session_id, seq) DO NOTHING`, and drop the COUNT, MAX and SELECT-all dedup reads. Cache session auth for the call's lifetime. | Each batch (up to every 2 s per call) runs 5 queries and re-reads every stored event of the session, so ingestion is O(n²). The unique index and runner-assigned `seq` already exist. | High | S:P4 |
| DB-4 | Delete in batches of about 10k with commits in between, and time-partition `audit_logs`, `session_events`, `sessions` and `webhook_deliveries` so retention can drop partitions. | Retention runs single-transaction DELETEs over millions of rows: WAL spikes, replica lag, long locks. | High | S:P6 |
| DB-5 | Add a `namespace` column and composite indexes to `audit_logs`, use keyset pagination, stream exports, and apply the `action` and `actor` filters. | Org admins can't see their own audit trail. Export ignores the dashboard's filters and is capped at 1,000 rows by default (10k maximum), so compliance export is impossible. | High | S:A1 |
| DB-6 | Fix SCIM listing: push the namespace filter into SQL with keyset paging, compare `email` directly (it is already lowercased), add a functional index for `external_id`, and add a `user_namespaces` join table. | A tenant-scoped SCIM list loads 10,000 users and filters them in Python, so it silently leaves out users beyond that and returns a wrong `totalResults`. `lower()` filters force sequential scans. | High | S:U1 |
| DB-7 | Replace `COUNT(*)` and analytics aggregates with rollups or counters, cache for 30–60 s, and refetch analytics on a timer. | `/overview` counts the whole sessions table on every 4 s poll, and analytics parses 5,000 JSON rows in Python. That takes seconds at 90M rows, multiplied by every tab. | Medium | S:P5 |
| DB-8 | Paginate the list APIs (`/v1/agents`, `/v1/pods`, `/v1/secrets`, `/v1/api-keys`, `/v1/webhooks`, `/v1/projects`, `/v1/quotas`) and the admin users list. Use one `GROUP BY namespace` query for quota usage. | They are unbounded. `/v1/quotas` gathers 4 queries per org at once and exhausts the DB pool with hundreds of orgs. `/v1/api-keys` loads revoked keys too. | Medium | S:M2, S:U1 |

## 9. Dashboard

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| UI-1 | Back the polling with server-side caching (informers or a 2–5 s TTL). Use CRD `status.counts` in `/overview`, poll per page, slow the "*" view to 30 s, and bound the per-namespace fan-out. | Every visible tab sends 5 requests every 4 s, including full pod LISTs fanned out per tenant namespace and two `COUNT(*)`. These run on the event loop that proxies audio and share the Kubernetes client pool with call setup. | Medium | S:D1 |
| UI-2 | Make mic toggles generation-guarded, and stop any existing stream before assigning a new one. | Two quick enables (`autoEnableMic` plus a click) leak a live microphone stream, and the browser's recording indicator stays on after Hang Up. This is a privacy issue. | Medium | C:D2 |
| UI-3 | Detect the end of a call with `GET /v1/sessions/{id}` on a chained `setTimeout`. | The Playground looks for its own session in the newest 25, so on a busy agent the call never ends locally. The ticks of the async `setInterval` can also overlap. | Medium | C:D4, S:D2 |
| UI-4 | Move session status and search filters to the server, with keyset cursors. | The Sessions page filters the newest 100 rows only, so older active calls disappear. | Medium | S:D2 |
| UI-5 | Move the abort and request-id pattern into one `useResource` hook (or TanStack Query) that clears flags in whichever request settles last. | Background polls abort a manual sync, and the spinner stays stuck. The same bug is in the timeline and log drawers, where the Refresh button sticks. The pattern is copied about six times. | Low | C:D1 |
| UI-6 | Keep `connecting` true until `onopen` or `onclose`, and add `if (wsRef.current !== ws) return` to socket handlers. | A double click on telephony Connect claims two pods, and a late close from an old socket disconnects the current call. | Low | C:D3 |
| UI-7 | Show the login screen only on 401. | Any failure of `/auth/me` or `loadProjects`, including a 5xx during a rollout, logs the user out visually. | Low | C:D4 |
| UI-8 | Build the pods-by-agent `Map` once in `useMemo`, and virtualise long lists. | `pods.filter` per agent row is O(agents × pods) on every poll and keystroke. | Low | S:D3 |
| UI-9 | Stream pod logs with `follow=true`, and add incremental timeline fetches (`?afterSeq=` is new server work). | Follow mode re-fetches the whole tail every 3 s, and the timeline drawer reloads everything. | Low | S:D4 |
| UI-10 | Split `Agents.tsx`, `Sip.tsx` and `Playground.tsx` (per-transport adapters behind a `useVoiceSession` hook, forms in `useReducer`). Use typed API errors instead of `"401:"` prefixes, and remove the module-level `activeNamespace`. | Very large components (64 and 41 `useState` calls, a 530-line `handleConnect`) and shared refs cause UI-2 and UI-6. **(still present)** | Low | C:X8, C:D4 |

## 10. Helm chart and infrastructure

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| OPS-1 | Drain WebSockets on SIGTERM: fail readiness, wait for proxied sessions to end, set the grace period configurable up to the longest session, and use `maxUnavailable: 0`. | uvicorn closes every open WebSocket with code 1012 as soon as shutdown starts, and the gateway has no drain code. So **every** proxied WebSocket or telephony call on a pod drops about 5 s into any rollout or scale-down, whatever its length. LiveKit and Daily media is not affected. | High | S:H1 |
| OPS-2 | In client-side render mode, fail when `postgresql.enabled` is set without `existingSecret` or explicit passwords. Add PostgreSQL to `infraUsed`. | Under Argo CD, Flux or `helm template`, the bundled PostgreSQL password is regenerated on every render (reproduced). The DB keeps its initdb password, so gateways crash-loop after their next restart. `productionGuard` does not catch it. | High | C:H1 |
| OPS-3 | Pin `fullnameOverride` and `nameOverride` for each subchart, and add a chart test that checks rendered Service names against the selectors. | The hand-derived Valkey HAProxy name truncates to 54 characters while the subchart uses 55 (reproduced with a 48-character release name), so the gateway points at a Service that doesn't exist. The new host-network policies reuse these selectors. | Medium | C:H4 |
| OPS-4 | Restart Valkey and livekit-server when their credentials change: hash their Secrets, or detect rotation and print a restart step in NOTES. | With the default `usersExistingSecret`, rotating the Redis password or LiveKit secret restarts only the clients (reproduced). Readiness then fails, or tokens are rejected. | Medium | C:H2 |
| OPS-5 | Drop `helm.sh/chart` and `app.kubernetes.io/version` from pod-template labels. | Every chart bump restarts SIP (Recreate, 1 replica) and coturn, dropping live calls. | Medium | C:H5 |
| OPS-6 | Require `networkPolicy.apiServerCidrs` when `productionGuard` is on. | Discovered API-server IPs are frozen into NetworkPolicies as `/32`s. A control-plane IP rotation on EKS, GKE or AKS cuts the gateway and operator off. | Medium | C:H5 |
| OPS-7 | Add a gateway HPA, a `maxUnavailable: 10%` PDB and zone topology spread. | There is no HPA, the PDB is `minAvailable: 1` and only renders when replicas are more than 1, and the spread is hostname-only and soft. A node-pool upgrade can evict almost every replica. | Medium | S:H2 |
| OPS-8 | Document maintenance windows for the active-calls PDB, and consider bin-packing warm pods. Allow tenants to opt out. | `maxUnavailable: 0` plus `safe-to-evict: false` stalls drains until calls of up to 4 h finish. Gateway-provisioned tenants always get the PDB. **(still present: C16)** | Medium | S:H7, C:H5 |
| OPS-9 | Scale tenant quotas per plan, validate `maxAgents` against the quota at deploy time, and skip the replace when nothing changed. | The default `pods: 100` per namespace (shared by all agents in it) is below `maxAgents ≤ 500`, and the agent silently shows `Degraded`. | Medium | S:H8 |
| OPS-10 | Recommend `Cooldown` reuse for trusted single-tenant agents, and alert on pod-create latency. | The default `reusePolicy: Never` makes every call a pod delete plus create: scheduler, CNI, kubelet, quota admission and the operator reconciles (OPR-2). The call rate is capped by cluster churn. | Medium | S:K1 |
| OPS-11 | Put a pull-through registry mirror in front of agent pods, or pin digests with `IfNotPresent` on trusted clusters. | `forceImagePullAlways` puts the registry on every pod start. A registry outage means no warm pods. | Medium | S:K2 |
| OPS-12 | Widen the SIP RTP range, make coturn configurable (DaemonSet or Deployment), and enable the LiveKit HPA on a dedicated pool. | SIP allows about 100 calls per bridge with 1 replica, and coturn has 1 replica hard-coded. The LiveKit UDP mux is probably on, so its port range is likely not the limit. | Low | S:H9 |
| OPS-13 | Move the CRD out of `crds/` (or add an upgrade Job), so Helm upgrades it. | Helm never upgrades the CRD. **(still present: C13)** | Low | C:H5 |
| OPS-14 | Pass structured dicts to `secretChecksum` instead of string prefixes. | `pg:` only works by falling into the "unknown id" branch. The `__voiceplaneSecrets` memo mutates `.Values.platform`. | Low | C:H5, C:X8 |
| OPS-15 | Add `maxItems` to CRD arrays (`env`, `secretRefs`, `tolerations`). | Object size can creep towards etcd's 1.5 MB limit. | Low | S:M5 |

## 11. Runner, pipecat integration and CLI

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| RUN-1 | Match timeline frames with `isinstance` against the pipecat classes. | `type(frame).__name__` misses `UserAudioRawFrame` (a subclass of `InputAudioRawFrame`, which LiveKit and Daily emit by default) and `SpeechOutputAudioRawFrame`. Recordings on the main transports silently contain only the bot's side. | High | C:N4 |
| RUN-2 | Call `sig.bind_partial` inside the `try` and `orig_init` outside it, and install the hook explicitly instead of at import time. | A `TypeError` inside `PipelineWorker.__init__` makes the patch run the constructor a second time, which doubles init and adds a second timeline observer. The pipecat `<2` pin already exists. | Low | C:N5 |
| RUN-3 | Report DTMF A–D as rejected. | `KeypadEntry` has no A–D in pipecat 1.17. The API accepts them, the error is suppressed, and they are reported as `dispatched`. | Low | C:N6 |
| RUN-4 | Use `frame.timestamp` for offsets, and resample off the hot path (numpy or soxr). | Track offsets use the time the observer dequeues each frame, and pure-Python resampling makes the user and bot tracks drift apart under load. | Low | C:N6 |
| RUN-5 | Keep references to example-bot tasks and cancel them on disconnect. | Fire-and-forget `create_task` calls outlive `room.disconnect()`. **(still present)** | Low | C:N6 |
| RUN-6 | Derive the CLI `agent start` timeout from `coldStartTimeoutSeconds`. | The fixed 65 s gives up while the gateway is still starting a session (up to 600 s), and a manual retry starts a second one. | Low | C:§7 |
| RUN-7 | Make `voiceplane dev` fail on a malformed `[env]` and use `serve_runner`. | It silently ignores bad TOML, and local dev has no drain handling. | Low | C:§7 |
| RUN-8 | Preserve unknown keys when the CLI rewrites its config. | Only 4 keys are written back. The write itself is atomic and safe. | Low | C:§7 |

## 12. Uncommitted host-network work

These come from the current working tree (`host_network.py`, `operator/main.py`, chart), not from either review.

| ID | Task | Issue / why fix | Sev | Source |
|---|---|---|---|---|
| HN-1 | Take `ensure_tenant_namespace` off the per-agent pod-create path, or make it lock-free per namespace with a timeout. | It runs inside the per-agent lock on every reconcile that creates pods and takes one **global** lock shared with the full `sync_once` pass. A slow resync on a large cluster stalls pod creation for every agent, and its API calls have no timeout (RES-1). | Medium | new |
| HN-2 | Paginate and watch instead of re-listing, and replace per-namespace policies only when the node set changes, in bounded parallel. | Every 15 s the leader LISTs all nodes, CiliumNodes, tenant namespaces and cluster-wide NetworkPolicies without pagination. Node churn triggers a serial replace in every tenant namespace, and ipBlocks per policy are still O(nodes). | Medium | new, S:H5 |
| HN-3 | Re-check leadership before writes in `sync_once` and `ensure_tenant_namespace`. | They check `is_leader()` only on entry, which repeats RES-6. | Low | new |
| HN-4 | Keep the static `hostNetworkCidrs` path documented as small-cluster only. | With discovery on, node addresses go into operator-owned policies. The environment-variable size and "policy change blocks pod creation" problems now apply only to static `hostNetworkCidrs`. | Low | S:H5 |
