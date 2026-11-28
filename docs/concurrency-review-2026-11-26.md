# Voiceplane code review: concurrency, brittleness and maintainability

- **Date:** 2026-11-26
- **Commit:** `d374d6c` on `helm-official-dependencies-and-sip`. All line numbers refer to this commit.
- **Not covered:**
  - The uncommitted edits that appeared during the review: the `operator/main.py` host-network policy sync, `host_network.py`, and changes to `_helpers.tpl`, `rbac.yaml`, `operator.yaml` and `values.yaml`. In the working tree, `operator/main.py` lines after about line 160 are shifted by roughly +12 to +30 compared with the numbers cited here. The `_helpers.tpl` numbers cited here are unaffected, because its only edit is after line 1247.
  - `tests/`, `scripts/`, `deploy/` (kind manifests), the Dockerfiles and CI workflows. The previous review covered these.
  - Only about 600 of the 2,230 lines of `dashboard/src/pages/Agents.tsx` (the secrets fetch, the drawers and `handleDeploy`).
- **Scope:** the gateway (core, routes, transports), operator, runner, common, CLI, examples, dashboard and Helm chart. The review looked for race conditions, asyncio misuse, missing locks or atomicity, cleanup that stops at the first failure, swallowed errors, fragile coupling and hard-to-maintain code.
- **Method:** read-only. Four parallel passes (gateway core, gateway routes and transports, operator/runner/CLI, dashboard/Helm), then a second check of the high-impact items against the code.
- **Legend:**
  - **✔** means the reviewing session re-read the cited lines and confirmed the mechanism. Items marked **(repro)** were also executed.
  - Items without ✔ were checked by the area reviewer against the cited lines.
  - *Plausible* means the code path is real but the timing or the effect on the far side was inferred. Nothing here was load-tested.
- **Related documents:**
  - `docs/code-review-2026-11-25.md`, the previous review. Items from it that are still present are marked **(still present: Cn/Sn)**.
  - `docs/scalability-review-2026-11-26.md`, which covers throughput and fan-out. This review does not repeat it.

---

## 1. Summary

The core claim and release primitives are well built: Redis Lua scripts with owner compare-and-delete, a durable webhook queue using `SKIP LOCKED`, unique-index numbering, and a Postgres advisory lock around migrations. The bugs sit in the code **around** those primitives:

- **Two writers share the pod state label** (the gateway and the operator), and **neither writes it conditionally.** A third copy of the state lives in the runner's memory. Each writer can overwrite another's state with an older view.
- **Cleanup code runs in sequence with no isolation.** A failure, or a `CancelledError`, part-way through `finish_session`, the runner's session `finally`, `delete_agent` or `roll_agents_using_secret` skips every later step. The state flip that would allow a retry has usually already been committed.
- **Errors that mean "state has diverged" are logged and dropped.** Examples: `patch_pod_state`, malformed tenant-isolation JSON, and the CSRF cookie parser.
- **Optimistic concurrency is defeated by design.** `upsert_agent` re-reads `resourceVersion` just before replacing, so every stale read-modify-write in the routes, CLI and dashboard wins.
- **There are no timeouts** on Kubernetes API calls, Redis sockets or SSRF DNS lookups, in either the gateway or the operator.

### Top 10 to fix first

| # | Finding | Area | Sev |
|---|---|---|---|
| 1 | [R1](#r1) A LiveKit dispatch rule `roomPrefix` match routes another tenant's rooms to your agent | gateway routes | High |
| 2 | [O1](#o1) The operator re-registers a warm pod into Redis right before it deletes the pod | operator | High |
| 3 | [N1](#n1) A cancelled or failing runner session `finally` leaves the pod stuck in ACTIVE | runner | High |
| 4 | [G1](#g1) The `finish_session` tail is not isolated, so the pod and tokens leak with no retry | gateway core | High |
| 5 | [G2](#g2) `patch_pod_state` swallows non-404 errors, so the reaper kills live calls | gateway core | High |
| 6 | [H1](#h1) The bundled PostgreSQL password is regenerated on every GitOps render | Helm | High |
| 7 | [X1](#x1) Pod state labels are written blindly by the gateway and the operator | cross-cutting | High |
| 8 | [X2](#x2) `upsert_agent` turns every read-modify-write into last-writer-wins | cross-cutting | Medium |
| 9 | [G3](#g3) The CSRF middleware's `SimpleCookie` parse can be blinded by one malformed cookie | gateway core | Medium |
| 10 | [R2](#r2) Transport validation runs after a warm pod is claimed, so each rejected start destroys a warm pod | gateway routes | Medium |

---

## 2. Cross-cutting patterns

These problems recur across components. Fixing each pattern once (a helper, a convention, a test) is cheaper than fixing every instance separately.

<a id="x1"></a>
### X1. ✔ Pod state labels are written blindly by the gateway and the operator (High)

Two components change the `voiceplane.ai/state` label (pending → warm → active → draining → terminated), both with plain strategic-merge patches:

- **the gateway:** `k8s_client.py:498` `patch_pod_state`, called from the claim and release paths;
- **the operator:** `main.py:249-264` (DRAINING) and `main.py:340-358` (WARM).

The Redis keys are written by the gateway and the operator too. The runner keeps a third copy of the state in memory ([N1](#n1), [N2](#n2)). No label patch checks the current value or a `resourceVersion`. Concrete races:

- **Operator WARM overwrites a fresh ACTIVE.** In `operator/main.py:340-359` the operator calls `register_warm_pod(..., publish_ready=True)` *before* it patches the label to WARM. A gateway woken by that publish can claim the pod and patch ACTIVE first. The operator's later patch then sets WARM again on a pod in a live call. Over the next reconciles, `reconcile_active_set` (`redis_sync.py:174-193`) sees a non-ACTIVE pod past the 15 s claimed-at grace and deletes its owner key. The pod can then be re-registered as warm and claimed a second time, or deleted as excess, mid-call. The gateway's Cooldown release patches the label to WARM *before* re-registering the pod in the warm set, to avoid this hazard (`pool_manager.py:318-321` comment); the operator does the opposite. *(Ordering ✔ in `main.py:340-358`; interleaving plausible — rare but severe.)*
- **Operator DRAINING overwrites the gateway's TERMINATED or WARM.** The operator's pod LIST shows an old-revision pod as ACTIVE. The call ends and the gateway patches TERMINATED. The operator then writes DRAINING (`main.py:249-264`, used at `:336`, `:392`). The idle pod now waits `drainGracePeriodSeconds` (default 3600 s) and counts toward `occupied` (`reconciler.py:264`), holding a `maxAgents` slot for up to an hour.
- **Redis rehydration from a stale snapshot** (`redis_sync.py:139-172`, ✔). Any pod that the reconcile's earlier LIST showed as ACTIVE and that is no longer in the active set is re-added with `SADD`, `SET pod_owner … nx` and `SET session … ex=ttl nx`. A gateway release that lands between the LIST and the rehydrate removes the pod from the set, so this branch puts it back, with an owner key holding the old session ID. `REGISTER_WARM_POD_LUA` then refuses the pod, so a Cooldown pod drops out of the pool, and a stale session-routing key lives for about an hour. *(Code path ✔; timing plausible.)*

**Fix:**
- Give every state-label write a precondition: a JSON patch with a `test` op on the expected current state, or a `metadata.resourceVersion` precondition.
- Treat a 409 or 422 as "someone else moved it", re-read, and re-plan.
- In the operator, patch the label first, then register in Redis, then publish.
- Only rehydrate Redis when it looks wiped (for example, a missing sentinel key), not on every pass.
- Put a single `transition_pod_state(pod, expected, new)` helper in `voiceplane_common` and use it from both components.

<a id="x2"></a>
### X2. ✔ `upsert_agent` turns every read-modify-write into last-writer-wins (Medium)

`k8s_client.py:213-218`:
```python
existing = await custom.get_namespaced_custom_object(...)
body["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
updated = await custom.replace_namespaced_custom_object(...)
```
It is wrapped in `_retry_on_conflict` (`:55-68`), which retries 409s with a *fresh* read. A `resourceVersion` read a millisecond before the write protects nothing, and the 409 retry guarantees that the caller's stale spec wins. Every caller reads the spec earlier, mutates a copy and calls `upsert_agent`:

| Caller | Read → write |
|---|---|
| Canary update | `routes/private.py:507 → 619` |
| Promote | `private.py:656 → 675` |
| Restart | `private.py:772 → 775` |
| Rollback | `private.py:418 → 422` |
| Provider configure | `routes/providers.py:425 → 450` |
| Secret roll fan-out | `k8s_client.py:1326-1333` |
| CLI `deploy` / `agent canary` | `cli/main.py:986-990 → 1060`, `:1300-1323` |
| Dashboard agent drawer | `dashboard/src/pages/Agents.tsx:517-520` (spec captured when the drawer opens) |

**Effects:**
- `PATCH /scale` runs while `PUT /canary` is in flight, and the canary write puts the old `scaling` back.
- A secret-digest roll races a deploy, and the image change is reverted.
- An operator aborts a canary while a CLI deploy is in flight, and the canary comes back.
- The body's `metadata` is only `{name, namespace}`, so the PUT also replaces labels, annotations and finalizers with an empty set. That strips kopf's annotations and finalizer on every upsert. *(Effect on kopf is plausible.)*
- The CLI's `_try_fetch_existing_agent_spec` returns `None` on a 200 with a body that is not JSON (`cli/main.py:492-495`), even though its docstring says it fails loudly. The deploy then posts a spec built only from the TOML.

**Why it was built this way:** the `_retry_on_conflict` docstring explains that the fresh re-read is deliberate. The operator's status writes bump `resourceVersion` every time pods come and go, so a strict caller-supplied `resourceVersion` would fail with 409 almost constantly on a busy agent.

**Fix,** which keeps that property:
- Pass a **mutator closure** (`lambda spec: spec.with_canary(...)`) that `_retry_on_conflict` re-applies to each fresh read, so the change merges onto the latest spec instead of replacing it.
- Alternatively, use JSON merge-patch or server-side apply on only the fields being changed. That also means `metadata` is never replaced.
- For whole-spec writes from humans (the CLI `deploy`, the dashboard drawer), compare the `metadata.generation` or revision hash the client read, not `resourceVersion`. Status writes don't change those, so a conflict there means a real concurrent spec edit, and the client should get a 409.

<a id="x3"></a>
### X3. Cleanup and fan-out loops stop at the first failure (Medium–High)

The same shape recurs: commit the point of no return, then run N side effects in sequence with no isolation.

| Where | What is skipped after a failure |
|---|---|
| `session_lifecycle.py:130-205` `finish_session` | See [G1](#g1) |
| `runner/server.py:723-775` session `finally` | See [N1](#n1) |
| `k8s_client.py:1326-1348` `roll_agents_using_secret` | Every agent after the first failure. The route returns 500 although the secret has already been written (`private.py:1300`, `providers.py:467`). |
| `routes/private.py:827-833` `delete_agent` (CR, then ConfigMaps, then revisions) | The retry gets 404 at `:828`, so orphaned ConfigMaps and revisions are never cleaned up. |
| `routes/public.py:1049-1064` inbound SIP rollback | `delete_session`, then `redis.delete`, then `release_pod`. If the first step fails, the pod is never released. **(still present: C4)** |
| `routes/public.py:522-533`, `:973-994` | Token minting and `redis.set` run after `claim_pod` but before the `try`, so a Redis error leaks the claimed pod. **(still present: C4)** |
| `main.py:232-245`, `:322-329` lifespan | A failing `init_db` or `recordings.close()` skips closing Redis, Kubernetes and the DB. |
| `operator`, via `ignore_404` (`main.py:251,353,406`) | One pod's 403/409/422 aborts deletes and creates for every other pod, on every pass. |
| `public.py:649`, `:1049` `except Exception: …; raise` | A `CancelledError` (a `BaseException`) skips the rollback entirely. Latent today, because nothing cancels handlers outside shutdown. |

**Fix:**
- After the commit, run each step in its own `try`, collect the errors and log them.
- Use `try/finally` or `except BaseException` for rollbacks.
- Use `contextlib.AsyncExitStack` in the lifespan.
- For anything that must eventually happen (pod release, object deletion), record intent first (an outbox row or a `finishing` status) and have the reaper retry it until it succeeds.

<a id="x4"></a>
### X4. No timeouts on Kubernetes, Redis or DNS (Medium)

- **Gateway:**
  - `client.ApiClient()` (`k8s_client.py:131`), and no `_request_timeout` anywhere.
  - `Redis.from_url(...)` (`main.py:232-237`) with no `socket_timeout`, `socket_connect_timeout`, `health_check_interval` or `max_connections`.
- **Operator:** the same for Redis (`main.py:229-234`) and for every `_core_v1` / `_custom_api` call. These calls run **under the per-agent `asyncio.Lock`**.
- **SSRF resolver:** `ssrf.py:112,182` runs `asyncio.to_thread(_resolve_host_ips, …)` outside httpx's connect timeout. The lookup cannot be cancelled, and it shares the default executor with scrypt login and SAML parsing.

**Failure scenario:**
- A half-open API-server connection or a stalled Valkey failover hangs `patch_pod_state`, and with it session start.
- The gateway reaper's single loop never finishes its pass, its 55 s lease expires, and the next replica's pass hangs in the same way.
- In the operator, one hung call holds `_agent_lock` indefinitely, so timer, pod-event and demand reconciles all queue behind it.
- A pub/sub connection that dies silently leaves `listen()` blocked forever.
- Blackholed tenant DNS (a webhook URL or ICE server) uses up executor threads, and login latency rises. *(Hang plausible; missing timeouts ✔.)*

**Fix:**
- Set `_request_timeout` per call, or wrap calls in `asyncio.timeout(...)`.
- Configure Redis with `socket_timeout`, `socket_connect_timeout`, `socket_keepalive`, `health_check_interval` and `max_connections`.
- Wrap `reconcile_agent` in `asyncio.timeout`.
- Give the SSRF resolver its own bounded executor with `wait_for`, or use an async resolver.

<a id="x5"></a>
### X5. Check-then-act quotas (Medium)

- **Concurrent sessions:** `_enforce_org_session_quotas` (`public.py:331-339`, `:453`, `:934`) counts `status == 'active'` rows (`db.py:1619-1636`). The row is only inserted at `public.py:593`, after `claim_pod` and prepare, which can mean waiting out a cold start (up to `coldStartTimeoutSeconds`).
- **maxAgents:** `agent_spec_guard.py:25-32` compares `len(await list_agents())` with the limit.

**Failure scenario:** with `maxConcurrentSessions=5` and 4 active, ten concurrent starts during a cold start all read 4 and all succeed. The more gateway replicas there are, the worse this gets.

**Fix:** reserve atomically with a Redis Lua `INCR`-if-below-limit per namespace, released in `finish_session` and on rollback. Alternatively, take `SELECT … FOR UPDATE` on the `OrgQuotaRow` in the same transaction that inserts the session row.

<a id="x6"></a>
### X6. Post-commit bookkeeping can fail the request (Medium)

These steps run *after* an irreversible side effect, and an exception in them turns success into a 500:

- `record_audit` after the Twilio or Telnyx `POST /Calls` has placed a PSTN call (`public.py:1501`).
- `update_session_metadata` after `create_sip_participant` has started ringing (`public.py:1257`).
- `emit_event` after `/activate` (`public.py:716`).

Inside the quota check, an `emit_event` failure turns a 429 into a 500 (`public.py:341`). `emit_event` itself loads every active webhook and runs an unguarded `json.loads(row.events_json)` (`webhooks.py:280-295`, `db.py:1104-1117`).

**Failure scenario:** a DB blip during `record_audit` returns 500 to a dial-out client that retries, and the callee gets two calls. On start, the first session stays active and the client never receives its token.

**Fix:**
- Make bookkeeping best-effort: log it, count it, and enqueue a retry.
- Write webhook deliveries in the same transaction as the state change (an outbox).
- Accept an `Idempotency-Key` on dial-out and session start.

<a id="x7"></a>
### X7. Lost updates on list-valued session metadata (Low)

- `routes/private.py:1215-1219` rebuilds `egressIds` from the `session.metadata` snapshot read at the start of the request.
- `public.py:705-707` writes `{"egressIds": [egress_id]}` outright.
- `db.py:481-499` `update_session_pod` rewrites `metadata_json` without the CAS loop that `update_session_metadata` uses.

**Failure scenario:** two concurrent recording starts each write a one-element list. The lost egress ID can never be stopped, because `:1249` returns 404 for it.

**Fix:** add a DB helper that appends to a list inside the CAS loop, and route `update_session_pod` through the same CAS.

<a id="x8"></a>
### X8. Other recurring maintainability patterns

- **A new HTTP client for every call** (still present): the session proxy (`public.py:313`, `:1887`), LiveKit Twirp (`livekit.py:248`), S3/GCS in `recording_storage.py` (`close()` is a no-op), `post_runner_stop` and `post_runner_command` (`session_lifecycle.py:79,97`), and webhooks. There is no connection reuse, and `SafeAsyncHTTPTransport` still overwrites httpx's private `_pool` (`ssrf.py:225`). Keep one client per concern on `GatewayContext` and close it in the lifespan.
- **Matching on class names and message strings instead of types:**
  - `timeline.py:378` matches `type(frame).__name__` (see [N4](#n4)).
  - The dashboard matches `"401:"` and `"404:"` prefixes (`useClusterData.ts:78`, `Sip.tsx:189`), because `client.ts:762-764` throws `Error("${status}: …")` **(still present)**.
- **Mutable shared state outside the owner:**
  - The dashboard's module-level `activeNamespace` (`client.ts:682`) duplicates React state **(still present)**.
  - The Helm `__voiceplaneSecrets` memo mutates `.Values.platform` (`_helpers.tpl:299-300`).
  - `SESSIONS_ACTIVE` is read through the private `_value` (`session_lifecycle.py:187-189`).
  - The runner reaches into `recorder._pcm.clear()` (`server.py:751`).
- **God modules and handlers** (still present):
  - `db.py` (2.6k lines), `routes/public.py` (2.2k), `routes/private.py` (1.75k), `cli/main.py` (2.1k), `runner/server.py` (1.2k), `_helpers.tpl` (1.3k).
  - `Agents.tsx` has 64 `useState` calls, and `openNewDrawer` calls about 45 setters.
  - `Playground.tsx`'s `handleConnect` is about 530 lines and inlines five transports.
  - The SIP start path and the main start path have drifted: the SIP path has no warm re-claim, no autoRecord and no isolated rollback.

### X9. Fragile library usage

| Library / API | Where | Why it is brittle | Prefer |
|---|---|---|---|
| `http.cookies.SimpleCookie` | `csrf.py:39-48` | Stops parsing silently on malformed input, and disagrees with the parser authentication uses ([G3](#g3)) | `starlette.requests.cookie_parser` |
| pipecat `PipelineTask.__init__` / `create_transport` monkeypatch | `runner/types.py:226-299`, applied at import (`:383`) | Breaks silently on pipecat refactors, can run `__init__` twice ([N5](#n5)), and there is no `<2` pin | An explicit observer or hook API, plus a version pin and a smoke test |
| pipecat frames matched by `type(frame).__name__` | `runner/timeline.py:378` | Misses subclasses such as `UserAudioRawFrame` ([N4](#n4)) | `isinstance` against the imported classes |
| httpx private `_pool` | `ssrf.py:225` | A private attribute; any httpx release can break it | A custom `AsyncHTTPTransport` that wraps the pool, or a resolver hook |
| `prometheus_client` private `_value` | `session_lifecycle.py:187-189` | A private attribute; the gauge is per process anyway | Started and completed counters, or a custom collector |
| kopf without peering | `deploy/docker/python.Dockerfile:88`, `operator/main.py:733` | A custom Lease gates handlers, but kopf still marks events handled on non-leaders ([O2](#o2)) | kopf peering, or `--standalone` with one replica |
| `kubernetes_asyncio` defaults | `gateway/k8s_client.py:131`, the operator | No request timeout by default ([X4](#x4)) | `_request_timeout` on each call, or `asyncio.timeout` |
| `redis.asyncio` defaults | gateway `main.py:232-237`, operator `main.py:229-234` | No socket timeouts, no health check and an unbounded pool by default ([X4](#x4)) | Explicit `socket_timeout`, `health_check_interval` and `max_connections` |
| Hand-written S3 SigV4 and GCS clients | `recording_storage.py` | A new client per call, no conditional reads, and `close()` is a no-op | A shared client, or `aioboto3` / `gcloud-aio-storage` |
| Hand-written subchart name and selector helpers | `charts/voiceplane/templates/_helpers.tpl:374-516` | Already drifted from valkey 1.0.0 ([H4](#h4)) | `fullnameOverride` on each subchart |

---

## 3. Gateway: core modules

<a id="g1"></a>
### G1. ✔ `finish_session` commits first, then runs an unguarded cleanup tail (High)

`session_lifecycle.py:129-205`. `complete_session` flips the row to `completed`. It then runs `post_runner_stop`, which is best-effort, followed by these steps with no `try`:
1. `_reuse_settings` (`:101-111`), which calls `get_agent`;
2. `release_pod`;
3. the token `redis.delete`;
4. the room-lock delete;
5. the LiveKit and Daily room deletes;
6. `emit_event`.

**Failure scenario:**
- `get_agent` (`k8s_client.py:185-191`) only swallows 404s. It raises on any other API error, or when the CR fails pydantic validation, because `_crd_to_agent_response` (`:152`) is unguarded.
- Every later `/complete` gets `None` ("already finished"). `POST /sessions/{id}/stop` skips, because the status is no longer `active` (`private.py:956`). The reaper only scans `status == 'active'` rows (`db.py:1996`).
- As a result, the pod stays in `active_set` (a lost `maxAgents` slot), the tokens survive until their TTL, rooms are not deleted, and no `session.completed` webhook is sent.

**Also:**
- `complete_session` returns the same `None` when it loses five CAS attempts on `metadata_json` (`db.py:363-395`), so heavy concurrent metadata writes at end of call (the recording upload at `internal.py:230`) also skip the release.
- On the Cooldown release path (`pool_manager.py:294-336`), the Lua release removes ownership, then `patch_pod_state(WARM)` runs, then the pod is re-registered. Because `patch_pod_state` swallows errors ([G2](#g2)), a failed WARM patch still re-registers the pod while its label says ACTIVE. The next session's claim writes ACTIVE again, which hides the problem, but the operator's view is wrong in between. *(Plausible.)*

**Fix:**
- Isolate each step, and fall back to `ReusePolicy.NEVER` when `get_agent` fails.
- Add a `finishing` status, or a release-pending outbox row, that the reaper retries until `release_pod` succeeds.
- Return a distinct value when CAS attempts run out.

<a id="g2"></a>
### G2. ✔ `patch_pod_state` swallows every non-404 `ApiException` (High)

`k8s_client.py:498-502`:
```python
except ApiException as exc:
    if exc.status != 404:
        logger.warning("Failed to patch pod %s/%s state: %s", ns, pod_name, exc)
```

The claim path in `pool_manager.py:141-159` has a careful `except BaseException:` rollback for exactly this patch, and that rollback **never fires**.

**Failure scenario:**
- A 429 or 5xx from the API server during claim is swallowed. The claim "succeeds" with the label still `warm`.
- On a later pass, the reaper (`main.py:146-163`, ✔) sees a session whose pod label says `warm` and finishes the **live** call with reason `orphaned_pod_state_warm` and `delete_livekit_room=True`. The reaper only considers sessions older than 90 s.
- Meanwhile the operator's `reconcile_active_set` drops the owner key after its 15 s grace, so the pod can return to the warm pool and be claimed a second time. *(Second claim plausible.)*

**Fix:** raise on non-404 errors, or return a bool, so `_claim` rolls back and tries another pod. Callers that really want best effort can suppress the error explicitly.

<a id="g3"></a>
### G3. ✔ (parser repro) The CSRF check can be bypassed with one malformed cookie (Medium)

`csrf.py:39-48`. `_carries_session_cookie` parses the `Cookie` header with `http.cookies.SimpleCookie`. On bad input, `SimpleCookie` **silently stops parsing** rather than raising, so the `except Exception: return True` fail-closed branch never runs. Reproduced:

```text
raw = 'x=a"b; __Host-voiceplane_session=tok'
SimpleCookie  → []
starlette.cookie_parser → {'x': 'a"b', '__Host-voiceplane_session': 'tok'}
```

**Failure scenario:**
1. A same-site page (a sibling subdomain, the threat the module docstring names) sets `x=a"b; Path=/v1`. The longer path makes the browser send that cookie first.
2. The middleware concludes there is no session cookie and skips the Origin / `Sec-Fetch-Site` check.
3. Authentication, which uses Starlette's parser, still finds the session cookie and authorizes the POST.

Any benign malformed cookie on the parent domain disables the check in the same way.

*The parser behaviour was reproduced. The browser cookie ordering and the end-to-end request were not tested, so the chain is plausible.*

**Fix:** use `starlette.requests.cookie_parser`, the same parser authentication uses, or check for the cookie names as substrings of the raw header. Add a regression test with the input above.

### G4. Webhook lease has no fencing; `attempts` comes from a stale snapshot (Medium)

`webhooks.py:175-211`, `db.py:1161-1183`, `db.py:1247-1250`. `new_attempts = (delivery.attempts or 0) + 1`, and `update_webhook_delivery` writes `success` and `next_retry_at` unconditionally.

**Failure scenario:**
- A delivery outlives `webhook_lease_seconds`, for example because its DNS lookup has no timeout ([X4](#x4)). Replica B then re-claims it.
- Both replicas deliver and both write `attempts = N+1`, so the counter stalls and the attempt cap is bypassed.
- If A succeeds and B fails, B's later write flips the row back to `success=False`, and the event is sent yet again.

**Manual retry has the same problem:** `routes/projects_webhooks.py:370-384` POSTs directly with no claim, races the worker, and also re-sends deliveries that already succeeded. The envelope carries no delivery ID (`webhooks.py:34-38`), so receivers cannot remove duplicates.

**Fix:**
- Add a `lease_token` column, and finish with `UPDATE … WHERE id=:id AND lease_token=:tok`, with `attempts = attempts + 1` computed in SQL.
- Have manual retry re-queue the row (`next_retry_at = now`) instead of POSTing.
- Add an `X-Voiceplane-Delivery-Id` header.

### G5. Malformed tenant-isolation JSON silently disables isolation (Medium)

`config.py:42-49` `_parsed_json`: `except Exception: return None`. `k8s_client.py:977-1006` treats `None` as "no quota".

**Failure scenario:** a typo in `VOICEPLANE_TENANT_RESOURCE_QUOTA_JSON` or `…_LIMIT_RANGE_JSON` means new tenants get no ResourceQuota or LimitRange, with no warning. `ensure_tenant_isolation`'s docstring claims it fails closed. The group-role and namespace maps degrade the same way.

**Fix:** validate these settings with pydantic at startup, and add parse failures to `security_problems()` so the production guard refuses to start.

### G6. Retention deletes rows before objects (Medium, still present: C3)

`main.py:66-73`, `db.py:1968-1985`. The rows are deleted and committed, and only then are the objects deleted, each inside `try/except: logger.warning`.

**Failure scenario:** an S3 outage during the sweep permanently orphans every expired object. The deletes are also sequential, each on a new HTTP client, so a large sweep can overrun its 3540 s lock.

**Fix:** delete the object first, or mark rows `pending_delete` and remove them once the object delete succeeds.

### G7. Background leader locks are fixed-TTL leases with no renewal (Low)

The retention lock is `ex=3540` (`main.py:106-110`); the reaper lock is `ex=interval-5`, i.e. 55 s (`main.py:193-197`). A pass that runs longer than its TTL ([X4](#x4), or reaper starvation below) overlaps with another replica's pass. `finish_session` is idempotent, but the Kubernetes, room and runner-stop calls are duplicated.

**Fix:** renew the lease while the pass runs, or bound the pass with `asyncio.timeout(ttl)`.

### G8. Smaller items (Low)

- **Reaper starvation:** `list_active_sessions(older_than=cutoff, limit=500)`, ordered by `started_at ASC` (`main.py:121`, `db.py:1992-2002`). With more than 500 healthy long calls, newer orphans are never examined.
- **Non-atomic demand counter:** `pool_manager.py:207-212` sends `INCR` and `EXPIRE` as two separate commands. A crash or cancellation between them leaves a counter with no TTL, and the operator sees permanent demand. Use one Lua script, as `rate_limit.py` already does.
- **Per-process gauge:** `SESSIONS_ACTIVE` is per process and decremented only when `_value.get() > 0` (`session_lifecycle.py:187-189`). With more than one replica, a session that starts on A and completes on B never decrements, and the gauge drifts upward.
- **Revocation state only in Redis:** JWT revocation is stored only in Redis (`auth_service.py:275-312`). A Valkey restart without persistence re-validates every logged-out or deprovisioned token until it expires. Persist a per-user `sessions_revoked_at`.
- **Object-store TOCTOU:** S3 and GCS reads do HEAD then GET with no `If-Match` or `ifGenerationMatch` (`recording_storage.py:449-483`, `:623-647`). A re-upload in between produces a body that doesn't match its `Content-Length`.

---

## 4. Gateway: routes and transports

<a id="r1"></a>
### R1. ✔ A LiveKit dispatch rule `roomPrefix` match routes rooms across tenants (High)

`routes/public.py:890-939`. When `participant_joined` carries no agent in its metadata, the handler lists **all** SIP dispatch rules and accepts the first one where:
```python
if (rule_id_attr and item_id == rule_id_attr) or (prefix and room_name.startswith(prefix)):
    is_sip = True
    ...
    if not meta_ns:
        meta_ns = str(rm.get("namespace") or "").strip()
```
`SipDispatchRuleCreateRequest.roomPrefix` (`models.py:636`, default `"sip-"`) is not validated (`private.py:1697-1704`). The rule's namespace is the creator's namespace, but the prefix can be anything.

**Failure scenario:**
1. Tenant B creates a rule with `roomPrefix="acme_"`.
2. Gateway rooms for tenant `acme` are named `acme_<room>` (`livekit_room_for`, `livekit.py:477`). They carry no `namespace` in room metadata, so `meta_ns` is empty.
3. When any participant joins an acme web or outbound room, the prefix match sets `is_sip=True` (even for a participant that is not SIP), the agent becomes B's agent, and `meta_ns` becomes B's namespace.
4. The gateway mints a bot token for acme's room, and B's bot joins acme's call.

**Benign variants:**
- Two tenants on the default `sip-` prefix receive each other's calls.
- A prefix match on an earlier rule beats an exact `sip.ruleID` match on a later one.
- `meta_ns` and `agent_name` can come from two different rules.

**Also:**
- Every `participant_joined` in every room makes a `ListSIPDispatchRule` RPC on a new HTTP client.
- The quota check and `emit_event` run *before* the idempotency lock (`:934` vs `:939`), so the bot's own join produces a spurious 429 and a `quota.exceeded` event.
- `except Exception: rules = []` (`:893`) turns a LiveKit outage into a silent 200 with reason `not_sip_or_no_agent`.

**Fix:**
- Match only on `sip.ruleID`, and only for SIP-kind participants.
- Require the rule's namespace to equal the room's namespace prefix.
- Constrain `roomPrefix` when the rule is created (for example, it must start with `sip-<ns>-`).
- Take the lock before the quota check.

*Gateway logic ✔. Up to the bot token mint (`public.py:974`), nothing checks the room name against `target_ns`. Gateway-minted LiveKit tokens carry no metadata or attributes (`livekit.py:59-85`, `:219-235`), so web rooms reach the fallback. The end-to-end hijack assumes server-wide LiveKit webhooks, which inbound SIP needs.*

<a id="r2"></a>
### R2. ✔ Transport validation runs after a warm pod is claimed (Medium)

`claim_pod` runs at `public.py:501`; `_PREPARE_TRANSPORT[transport](start)` runs at `:577`. Several prepare steps reject requests:

- `livekit.py:575-592`: 400 for a bad room name, and 409 "room already active".
- `sip.py:13-21` and `moq.py:19-26`: 403 for session overrides.
- `smallwebrtc.py:403`: 400.
- `daily.py:164`: 400.

The rollback calls `release_pod` with the default `ReusePolicy.NEVER`, which patches the pod TERMINATED (`pool_manager.py:338-343`).

**Failure scenario:**
- Two clients start sessions with the same `livekitRoomName`. The second gets a 409, and a warm pod is destroyed.
- A script sending bad room names at the per-subject rate limit (120/min) drains the warm pool, so real users hit cold starts.
- Slow external calls also run while the pod is held: Daily makes three calls with a 10 s timeout each, plus ICE fetches and secret reads.

**Fix:**
- Split each transport into a pure `validate()` that runs before the claim and a `provision()` that runs after it.
- On a failure before activation, release the pod back to the warm pool instead of terminating it.

<a id="r3"></a>
### R3. The warm-retry branch can never see 409 and retries deterministic failures (Medium)

`public.py:324-328` maps every runner status ≥ 400, and every `httpx.HTTPError`, to 502. Line 607 then tests `first_exc.status_code not in (409, 502)`, so the 409 branch is unreachable.

**Failure scenario:**
- A runner that rejects `/activate` with a 400 or 422 gets the activation retried on a second pod, and the first warm pod is terminated.
- A 15 s timeout where `/activate` actually landed terminates the first pod and activates the same `session_id` on a second pod. For Daily or LiveKit, two bots briefly hold the same token. *(Double activation plausible.)*

**Fix:** raise a typed error that keeps the runner's status, and retry only on connect errors or 409/503.

### R4. The code ConfigMap is written before the CR (Medium)

`private.py:211-223` writes `upsert_agent_code_configmap` and then `upsert_agent`. `_write_stable_code` (`:328-338`) runs before `upsert_agent` (`:422`, `:675`).

**Failure scenario:**
- A CR write that fails (422 or 500) leaves the ConfigMap holding the new code, while `spec.codeSha256` still names the old code. The next pod restart on the old revision runs the new code.
- Two concurrent uploads can leave A's code in the ConfigMap with B's SHA in the CR.

**Fix:** use content-addressed ConfigMaps (`…-<sha[:12]>`). Write the CR to reference the new one, then garbage-collect old ones.

### R5. Telephony WebSocket starts sessions for calls that are already gone (Medium)

- **Hang-up during the handshake:** `websocket.py:357-365` returns defaults when the carrier disconnects mid-handshake. The gateway always has `?agent=`, so `public.py:2061` still claims and activates a pod for the hung-up call, which also counts toward quota and monthly usage.
- **Pod connect failure after activation:** if the pod-side WebSocket connect fails (`websocket.py:408`), the exception propagates and nothing calls `finish_session`. The session stays `active` until the runner's own timeout.

**Fix:**
- Have the handshake return an explicit `disconnected` flag, and abort before the claim when it is set.
- Wrap `proxy_websocket_to_pod` so that a connect failure calls `finish_session(status="error", stop_runner=True)`.

### R6. Errors that should be 4xx or 502 surface as 500 (Medium)

- **No `ApiException` handler:** `main.py:368` handles only `HTTPException`, so a Kubernetes `ApiException` becomes a 500, for example a CEL rejection (422) on `upsert_agent`.
- **Drift between routes:**
  - `private.py:1296-1299` maps `PermissionError` to 403, but `providers.py:416` does not. Providers also still writes the secret before the agent 404 check (`:422`). **(still present)**
  - A create-user race gives 500 in `auth.py:575-585` but 409 in `scim.py:671`.
- **Unmapped upstream errors:** Daily raises `ValueError` and `httpx.HTTPStatusError` from its provisioners (`daily.py:56,73-89`), and SmallWebRTC only catches `ValueError` (`smallwebrtc.py:330,403`).

**Fix:**
- Add one exception handler: Kubernetes 409 → 409, 422 → 400, 403 → 403, anything else → 502.
- Wrap provisioner errors as 502.

### R7. Smaller items (Low)

- **TURN key in logs:** the Metered TURN API key is in the query string (`smallwebrtc.py:206`). `raise_for_status()` puts the URL in its message, and `:328` logs it. The redaction filter is attached only to the `uvicorn.*` loggers (`log_redaction.py:41`).
- **Telephony webhook token** (`public.py:2115-2118`):
  - It is consumed *before* the scope and agent checks, so a transient Kubernetes 5xx followed by a carrier retry gives 401 and the call drops.
  - `if jti and not …` accepts tokens with no `jti` as reusable, while `/ws/session` (`:1948`) correctly rejects them.
- **Silent fallback to platform LiveKit:** `livekit.py:552-554` returns the platform `ctx.livekit` on *any* `get_agent` error, which contradicts the comment at `:556`. A Kubernetes blip routes room deletion, transfer or recording to the wrong LiveKit server.
- **Cold transfer picks the wrong participant:** `public.py:1611-1621` takes the first participant that isn't the bot, which may be the browser user or a `consult-*` leg.
- **Shared telephony rate limit:** the limit is keyed on provider plus carrier IP and shared across tenants (`public.py:1987-1992`).
- **Session proxy** (still present: C5):
  - It buffers whole responses (`public.py:1907`).
  - `_STRIPPED_PROXY_HEADERS` (`:105-124`) still lacks `keep-alive`, `te`, `upgrade`, `proxy-authorization` and `trailer`.
- **SAML ACS:** `await request.body()` still runs before the 512 KB check (`auth.py:430`). **(still present)**
- **Upstream exception text in responses (still present: S15):** `f"…: {exc}"` still appears in `public.py` (1245, 1250, 1349, 1440, 1603, 1637, 1660) and `private.py` (1017, 1211, 1259, 1526, 1555, 1588, 1619, 1648, 1707, 1738, 1746).

---

## 5. Operator

<a id="o1"></a>
### O1. ✔ A warm pod being scaled down is re-registered in Redis just before it is deleted (High)

`reconciler.py:255-258` puts a ready WARM pod into both `pods_to_sync_warm_redis` and `target_warm`. When `_reconcile_track` (`:311-322`) picks it as excess, it adds the pod to `pods_to_delete` and `pods_to_remove_warm_redis` and removes it from `warm_list`, but **not** from `pods_to_sync_warm_redis`.

`reconcile_agent` then runs, in this order (✔ `main.py:331-332`, `:361-372`, `:407`):
1. remove from Redis;
2. `register_warm_pod(..., publish_ready=False)`;
3. `delete_namespaced_pod`.

The register script only refuses pods that are claimed, so step 2 succeeds.

**Failure scenario:**
- When cooldown expires or `minAgents` drops, the deleted pod's meta key and warm-set entry are written back.
- `CLAIM_WARM_POD_LUA` can then hand the terminating pod to a caller. Because of [G2](#g2), the gateway doesn't notice the 404.
- If the pod object is gone before the next reconcile sees it as `deleting`, nothing removes the entry, because it has no TTL.
- Under Cooldown, the gateway's release path re-registers it again.

**Mitigation:** a ghost pod usually fails `/activate`, and the warm-retry path then tries another pod. The user mostly sees extra latency, but the ghost entry keeps coming back and adds 404 patch noise. It is rated High because the self-healing sync loop writes it back on every pass.

**Fix:** have `_reconcile_track` remove deleted pods from `plan.pods_to_sync_warm_redis`, or skip them in `main.py`. Add a unit test that asserts the two lists are disjoint. This is easy, because `plan_reconciliation` is pure.

<a id="o2"></a>
### O2. ✔ Leader election can split-brain on clock skew and does not fence in-flight work (Medium)

`leader.py:163-165`:
```python
expired = not holder or monotonic_expired or wall_expired
```
The comment says monotonic tracking prevents skew-based split-brain, but the `or wall_expired` term means a standby whose clock is about 15 s ahead takes over on its first read. `main.py:274` checks `is_leader` only on entry, so a reconcile that blocks ([X4](#x4)) keeps creating and deleting pods after the lease is lost. **Still present (C6):** kopf runs `-A` without peering or `--standalone` (`python.Dockerfile:88`), and non-leaders return early from `on_agent_delete` (`main.py:733`) after kopf has marked the event handled.

**Failure scenario:** two operators reconcile at once. Pods are created past `maxAgents`, and the two operators race each other's Redis writes.

**Fix:**
- Use only the locally observed (monotonic) expiry, as client-go does.
- Re-check `is_leader` before each mutating step, or pass a lease deadline into `reconcile_agent`.
- Use kopf peering.

### O3. A crashing bot is deleted and recreated in a tight loop and never shows as Degraded (Medium)

`reconciler.py:196-200` deletes `Failed` pods unconditionally, and the same pass recreates them. `pod_builder.py:294` sets `restartPolicy: Never`, so `CrashLoopBackOff`, the only waiting reason `reconciler.py:20-28` treats as an error, never appears.

**Failure scenario:** a bot that fails on import churns the API server, scheduler and registry as fast as the pods can start, while its status says "Scaling" with no message.

**Fix:**
- Back off per agent when it has recent `Failed` pods.
- Show the container's terminated reason and exit code as a `Degraded` condition.

### O4. The demand listener reconciles inline, one message at a time (Medium)

`main.py:594-601`:
```python
async for message in pubsub.listen(): ... await _reconcile_by_name(...)
```

**Failure scenario:**
- A burst of cold starts runs N full reconciles one after another. Agent B's cold start waits behind agent A's reconciles.
- Messages pile up in Redis's output buffer. Past the client output-buffer limit, the subscriber is disconnected and the wakeups are lost, leaving only the 15 s timer. *(Overflow plausible.)*

**Fix:** have the listener only set a pending flag per `(ns, agent)`, and let a worker coalesce the flags and reconcile across agents concurrently.

### O5. Code ConfigMap names collide across agents (Medium)

`common/constants.py:27-43`. For agent `foo`, `canary_code_configmap_name` gives `voiceplane-code-foo-canary`. For agent `foo-canary`, `code_configmap_name` gives the same name, and `pod_builder.py:91-96` accepts both agent names. Deploying `foo-canary` overwrites `foo`'s canary `bot.py`.

**Fix:** use a separator that cannot appear in agent names, or always add a hash suffix.

### O6. Still present from the previous review

- **C7:** `VoiceAgentSpec.model_validate` is unguarded (`main.py:288`), so an invalid CR is retried forever.
- **C8:** the status cache is set even when the PATCH failed and the error was swallowed (`main.py:631-633`, `:659-661`). It is never invalidated on a leadership change either.
- **C9:** the revision hash (`crd.py:289-327`) still leaves out `reusePolicy`, `drainGracePeriodSeconds` and `transports.*.secretRef`. Switching Never to Cooldown leaves self-exiting pods that the gateway re-registers, producing ghost entries like O1.
- **C11:** every managed pod event triggers a full reconcile (`main.py:745-759`). See the scalability review.
- **Low:** `_reconcile_locks.pop` runs while the lock may still be held (`main.py:729`).

---

## 6. Runner

<a id="n1"></a>
### N1. ✔ A cancelled or failing session `finally` leaves the pod stuck in ACTIVE (High)

`server.py:723-775`. The session wrapper's `finally` does network I/O, in order:
1. `collector.close()`, which can take up to 15 s;
2. the recording upload;
3. `_notify_gateway_complete`.

Only **then** does it take the lock, reset the state to WARM or TERMINATED, and set `_active_session_done`. Two ways to skip the reset:

1. **Cancellation.** `stop_active_session` (`:570-583`), and `begin_drain` (`:637-641`, `:657-661`, `cli.py:90-91,125-126`), wait `0.5 s if ws else 5.0 s` and then call `task.cancel()`. By then the bot has usually returned and the wrapper is inside `finally`. `CancelledError` is a `BaseException`, so it passes straight through `with suppress(Exception): await collector.close()` and the recording `except Exception`.
2. **Long error message.** `exit_reason = f"{type(exc).__name__}: {exc}"` (`:711`) has no length limit. `SessionCompletionRequest(exitReason=…)` (`:824-829`) is built outside any `try`, and `models.py:140` sets `max_length=1024`. A bot that dies with a long OpenAI or httpx error body raises `ValidationError` inside `finally`.

**Failure scenario** (either path): there is no completion callback and no recording. `state` stays ACTIVE and `/healthz/ready` keeps returning 200. Under Cooldown, the gateway re-registers the pod as warm, and every later `/activate` gets `409 "Pod is not warm"`.

**Fix:**
- Put the state reset and `_active_session_done.set()` in an inner `try/finally` that always runs.
- Run the slow cleanup under `asyncio.shield`, or in a separate task with its own deadline.
- Wait on `_active_session_done` instead of a fixed 0.5 s.
- Truncate `exit_reason` to about 1000 characters, and build the payload inside the `try`.
- **Still present:** the wrapper also swallows `CancelledError` at `:701`.

<a id="n2"></a>
### N2. The completion callback is sent before the runner resets its state (Medium)

`server.py:753-767` (and the connect watchdog at `:247-261`) notifies the gateway, and only then sets WARM. The gateway's `finish_session` re-registers a Cooldown pod in the warm set before it responds (`routes/internal.py:156`).

**Failure scenario:** a claim that lands in that window gets a 409, and the call fails to start. *(Plausible; the window is small.)*

**Fix:** reset the runner state first, then notify the gateway. Alternatively, have the gateway retry `/activate` on 409 (see [R3](#r3)).

### N3. The SmallWebRTC `_on_connection` callback doesn't check the session generation (Medium)

`server.py:426-444` captures `req` and `cancel_event` when it handles the offer, and later checks only that no task is running.

**Failure scenario:**
1. The watchdog or `/stop` ends session A while ICE is still finishing.
2. Session B is activated and waits for its client.
3. A's peer connection completes, and the callback starts `bot()` for A.
4. A's `finally` clears `_active_request`, which ends B.

*(Missing check ✔; interleaving plausible.)*

**Fix:** return early unless `self._active_request is req and self._cancel_event is cancel_event`.

<a id="n4"></a>
### N4. ✔ User audio is never recorded on LiveKit or Daily (Medium)

`timeline.py:378` matches `cls_name in ("InputAudioRawFrame", "OutputAudioRawFrame", "TTSAudioRawFrame")` exactly. In the installed pipecat 1.17, the LiveKit transport builds `UserAudioRawFrame` (`transports/livekit/transport.py:1266`), a **subclass** of `InputAudioRawFrame`. Daily does the same, and `SpeechOutputAudioRawFrame` is missed too. Recordings on the main transports contain only the bot's side, with no error. Use `isinstance` against the pipecat classes; the same applies to the other name-matched branches.

<a id="n5"></a>
### N5. The pipecat `__init__` monkeypatch can run the original constructor twice (Medium)

`types.py:250-261`. The `try` wraps `orig_init(*bound.args, **bound.kwargs)` itself, and `except TypeError: pass` falls through to a second `orig_init(...)`. Any `TypeError` raised *inside* `PipelineWorker.__init__` is swallowed, and init runs again on a half-built object. The patch is still applied as a side effect of importing the module (`:383`).

**Fix:** call `sig.bind_partial` inside the `try` and `orig_init` outside it. Pin `pipecat-ai<2` and install the hook explicitly.

### N6. Smaller items (Low)

- **Drain races SIGKILL (still present: C10):** `terminationGracePeriodSeconds` equals the drain grace (`pod_builder.py:296`, `cli.py:52-63,76`), so force-stop, upload and completion always race SIGKILL. Add about 30 s of headroom.
- **DTMF A–D are dropped silently:** `KeypadEntry(digit)` has no A–D in pipecat 1.17. The `ValueError` is suppressed, but the digit is still reported as `dispatched` (`server.py:512-528`).
- **Timeline timing and threading:**
  - Offsets use the time the observer dequeues the frame, not `frame.timestamp`.
  - Every non-16 kHz frame resamples in pure Python through `asyncio.to_thread` (`timeline.py:375,387-395`), so the user and bot tracks drift apart under load.
  - Two workers sharing one collector would mutate `_pcm` from two threads at once.
- **Flush failures logged only at DEBUG (still present):** `timeline.py:281-299`.
- **`/stop` is not tied to a session:** the signed body is empty, and `_force_stop` is set without the lock (`server.py:550-555`, `:1090-1093`). A delayed `/stop` ends whatever session is current.
- **Example bot fire-and-forget tasks (still present):** `loop.create_task(...)` with no kept reference (`examples/livekit-agent/bot.py:321,434,498,503`). The tasks outlive `room.disconnect()`.

---

## 7. CLI

- **No version check on read-modify-write:** `deploy` and `agent canary` have no version check, and a 200 that isn't JSON is treated as "no existing agent". See [X2](#x2).
- **Fixed start timeout:** `agent start` uses a fixed 65 s timeout (`cli/main.py:1384`), while `coldStartTimeoutSeconds` can be up to 600. The CLI gives up while the gateway is still starting a session nobody will connect to, and a retry starts a second one.
- **`voiceplane dev`:**
  - It silently ignores a malformed TOML `[env]` (`except Exception: pass`, `:893-894`).
  - It uses plain `uvicorn.run` instead of the runner's `serve_runner` (`:948`), so local dev has no drain handling.
- **Config rewrite drops unknown keys** (`config.py:445-458`, `:485-492`). The write itself is atomic and correct (`mkstemp` + `os.replace` + mode 0600).

---

## 8. Dashboard

### D1. ✔ Background polls abort a manual load and leave the spinner stuck (Medium)

`app/useClusterData.ts:55-103`. A manual refresh sets `syncing` (`:59`). The 4 s poll, or a page's `onRefresh`, then aborts it and bumps `refreshReqIdRef`. The manual request's `finally` sees a newer request id and skips `setSyncing(false)`. The newer request has `manual=false`, so it never clears the flag either. The Sync button stays disabled and spinning.

The same pattern affects `SessionTimelineDrawer.tsx:127,147,185-203` and `PodLogDrawer.tsx:62,77,104-122`: if a first load takes more than 3 s, `loading` stays true. This abort and request-id pattern is copied about six times.

**Fix:** move it into `useResource` (or TanStack Query) and clear the flags in whichever request settles last, or skip a background tick while a request is in flight.

### D2. Two quick mic enables leak a live microphone stream (Medium)

`Playground.tsx`: `toggleWsMic` (`:761-804`, assignment at `:785`), `toggleTelephonyMic` (`:832`) and the SmallWebRTC branch at `:1489`. Each calls `stopWsMic()`, then `await getUserMedia(...)`, then assigns `wsMicStreamRef.current = stream` with no check.

**Failure scenario:** `autoEnableMic` fires from `onopen` while the user also clicks "Enable Mic". Both calls resolve, and stream A is overwritten without being stopped. The browser's recording indicator stays on after Hang Up.

**Fix:** add an in-flight guard or generation counter, stop any existing stream before assigning a new one, and disable the button while a toggle is pending.

### D3. Telephony Connect re-enables before the socket opens (Low)

In the telephony branch, `finally { setConnecting(false) }` (`Playground.tsx:1104`) runs right after `new WebSocket(...)`. Neither `session` nor `connected` is set yet, so "Start & Connect" can be clicked again. The second click overwrites `wsRef`, and the first socket still sends its start handshake and claims a pod. `ws.onclose` (`:1093`, `:1253`) also doesn't check `wsRef.current === ws`, so a late close event from an old socket mutes or "disconnects" the current call.

**Fix:** keep `connecting` true until `onopen`/`onclose`, and add `if (wsRef.current !== ws) return;` to every socket handler.

### D4. Smaller items

- **Session-ended poll** (`Playground.tsx:494-506`):
  - It uses an async `setInterval`, so ticks can overlap.
  - It looks for the session in `listSessions(limit: 25)`, so on a busy agent it never finds it, and the call never ends locally.
  - **Fix:** fetch the session by id with a chained `setTimeout`.
- **`/auth/me` failures:** any failure, including a 5xx during a gateway rollout, shows the login screen (`useAuthSession.ts:76-90`). Only a 401 should.
- **Error-string matching and module-level namespace:** see [X8](#x8) (still present).
- **Large components:** `Agents.tsx`, `Sip.tsx` (40 `useState` calls) and `Playground.tsx` are very large (still present). D2 and D3 come directly from shared refs in `Playground` with no per-transport ownership. Give each transport its own adapter behind a `useVoiceSession` hook, and keep forms in `useReducer` or a form library.

---

## 9. Helm chart

<a id="h1"></a>
### H1. ✔ The bundled PostgreSQL password is regenerated on every GitOps render (High)

`charts/voiceplane/charts/postgresql/templates/_helpers.tpl:104-115` falls back to `randAlphaNum 32` when `lookup` returns nothing. `lookup` always returns nothing under `helm template`, Argo CD and Flux. The `clientSideRender` guard (`templates/validate.yaml:249-267`) only checks `voiceplane.infraUsed` (`_helpers.tpl:343-349`), which doesn't include the PostgreSQL passwords, so the render passes even with `productionGuard` on. Two renders differ only in `postgres-password` and `password`.

**Failure scenario:**
1. Argo CD applies a new Secret on every sync.
2. PostgreSQL reads `POSTGRES_PASSWORD_FILE` only at initdb, so the database keeps the original password.
3. After the next gateway restart, every replica authenticates with the new value and crash-loops.

The comment at `gateway.yaml:75-78` ("the dependency keeps it via lookup") is wrong for this mode.

*This session re-read the `randAlphaNum` fallback. The area reviewer ran the double `helm template` render and diffed it.*

**Fix:** in client-side render mode, fail when `postgresql.enabled` is true and neither `auth.existingSecret` nor explicit passwords are set. Add the PostgreSQL credential to `infraUsed` and `infraCredentials`.

### H2. Valkey and livekit-server don't restart when their credentials change (Medium)

The gateway, operator and SIP Deployments roll when credentials change, because `secretChecksum` covers them. But:

- Valkey's `checksum/secret` is omitted when `usersExistingSecret` is used.
- livekit-server hashes only its ConfigMap. Its key-file Secret is rendered by this chart (`livekit-server-support.yaml:26-36`) and isn't hashed.

**Failure scenario:** after a credential rotation, the clients restart with the new value and the servers keep the old one. The result is a stalled rollout (Redis AUTH fails readiness) or rejected LiveKit tokens. SIP, on host network with the Recreate strategy, goes down outright.

**Fix:** detect rotation by comparing the resolved value with the `lookup` result, then fail or print a `kubectl rollout restart` step in NOTES. Alternatively, document a `podAnnotations` rotation counter.

### H3. Migrations run in the gateway lifespan under a 60 s startupProbe (Medium)

- `main.py:244` runs `init_db()`, which takes `pg_advisory_xact_lock` and runs `upgrade head` (`migrations_runner.py:28-33`).
- The startupProbe allows 2 s × 30 = 60 s (`gateway.yaml:119-124`), and the strategy is RollingUpdate.

The advisory lock serializes replicas correctly. But replicas waiting on the lock spend their startup budget blocked. A slow migration (index builds on large tables, or the bundled PostgreSQL still starting) gets pods killed mid-migration. During the rollout, old pods run against the new schema.

**Fix:** run migrations in a `pre-install,pre-upgrade` hook Job, or in an initContainer with its own timeout. Adopt an expand/contract migration policy.

<a id="h4"></a>
### H4. Subchart names and selectors are re-derived by hand and have already drifted (Low–Medium)

`_helpers.tpl:374-516`.
- `_helpers.tpl:406` truncates the Valkey HAProxy name to 54 characters, but valkey 1.0.0 truncates to 55. With a release name of 48 or more characters and HAProxy enabled, the gateway points at a Service that doesn't exist.
- Any upstream rename on a subchart bump makes the NetworkPolicy selectors match nothing, so traffic is silently denied.

**Fix:** pin `fullnameOverride` and `nameOverride` for each subchart, and add a chart test that checks the rendered Service names and selectors against the rendered subchart objects.

### H5. Smaller items

- **Frozen API-server IPs:** discovered API-server IPs are frozen into the NetworkPolicy as `/32`s (`_helpers.tpl:931-980`). Control-plane IP rotation on EKS, GKE or AKS silently cuts the gateway and operator off from the API server until the next `helm upgrade`. Require `networkPolicy.apiServerCidrs` when `productionGuard` is on.
- **Chart-version labels on pod templates:** `podMetadata` (`_helpers.tpl:1205`) includes `helm.sh/chart` and `app.kubernetes.io/version`, so every chart bump restarts SIP (Recreate, 1 replica) and coturn and drops live calls.
- **CRD only in `crds/`** (still present: C13), so Helm never upgrades it.
- **Active-agents PDB on by default** with `maxUnavailable: 0` (still present: C16).
- **Secrets helper:** `secretChecksum` (`_helpers.tpl:87-119`) dispatches on string prefixes (`app:`, `ext:`, `pg:`), and `pg:` only works by falling into the "unknown id" branch. Pass structured dicts instead.

---

## 10. Done well

- **Warm-pool primitives:** claim, register, release and remove are each a single Lua script with owner compare-and-delete (`common/state.py:76-166`), so a stale or duplicate release is a no-op.
- **Cold start:** it combines pub/sub with 0.5 s polling and re-reads the revision during the wait. Demand is decremented in `finally` with a floor-decrement script (`pool_manager.py:228-262`), so a missed `pod-ready` message costs only latency.
- **Durable webhook queue:** deliveries are claimed with `FOR UPDATE SKIP LOCKED`, or a conditional UPDATE on SQLite. The worker clears its wake event *before* polling, so no wakeup is lost.
- **Numbering is correct across replicas:**
  - Unique indexes (migration 0008) plus a jittered `IntegrityError` retry, and `_key_lock` now uses a `WeakValueDictionary`. Prior C2 is fixed.
  - Migrations are serialized with a PostgreSQL advisory lock.
- **Blocking work is kept off the event loop:** scrypt, defusedxml and signxml all run in `asyncio.to_thread`.
- **WebSocket proxy:** it keeps both pump tasks, and cancels and gathers the pending one in `finally` (`websocket.py:443-454`).
- **Operator reconcile planner:** `plan_reconciliation` is pure and separate from the I/O, so O1 can be covered by a unit test.
- **Leader lease:** the Lease uses `resourceVersion` on replace. Only the `or wall_expired` term undermines it.
- **Gateway Cooldown release:** it deliberately patches the label before re-exposing the pod in the warm set (`pool_manager.py:318-321`). This is the ordering the operator should copy (X1).
- **Dashboard:** `useClusterData` polls with chained timeouts that never overlap and pause while the tab is hidden. The Playground's `connectGenRef` stops orphaned backend sessions after each await.
- **Helm:** the chart detects client-side render mode and refuses generated secrets in it (except PostgreSQL, H1). Its per-component checksums restart only the affected component. Host-network components use the Recreate or `maxSurge: 0` strategies they need.

---

## 11. Suggested fix order

1. **R1:** restrict dispatch-rule matching to `sip.ruleID` and the room's namespace, and validate `roomPrefix`. This is a security issue.
2. **O1 + G2 + N1:** together these cause "a call routed to a dead or stuck pod". Each fix is small and local:
   - O1: make the planner's lists disjoint.
   - G2: raise from `patch_pod_state`.
   - N1: always reset runner state in an inner `finally`, and truncate `exit_reason`.
3. **G1 / X3:** isolate the steps in `finish_session`, add a `finishing` state that the reaper can retry, and use `AsyncExitStack` in the lifespan.
4. **H1:** fail the client-side render when PostgreSQL has no stable password.
5. **X1:** add a conditional `transition_pod_state` helper shared by the gateway and the operator, and in the operator patch the label before registering in Redis.
6. **G3:** switch the CSRF middleware to Starlette's cookie parser, with a regression test.
7. **X2:** carry `resourceVersion` end to end (API, CLI, dashboard), and patch `spec` instead of replacing the whole object.
8. **X4:** add timeouts to Kubernetes, Redis and DNS in the gateway and operator.
9. **R2 / R3 / X5:** validate before claiming, keep the runner's status code, and reserve quota atomically.
10. **Tests to add:**
    - planner list-disjointness (O1);
    - runner cancellation during `finally` (N1);
    - a CSRF malformed-cookie case (G3);
    - a concurrent quota test with `asyncio.gather` (X5);
    - a `helm template` run twice with a diff, in CI (H1).
