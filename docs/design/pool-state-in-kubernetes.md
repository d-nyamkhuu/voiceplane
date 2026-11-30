# Design: warm-pool state lives in Kubernetes, not Redis

Status: **accepted and implemented** (2026-11-29). Research and sources: [pool-state-research.md](pool-state-research.md).

## Problem

Warm-pool state is kept twice:

- in pod labels (`voiceplane.io/state`, `voiceplane.io/session-id`, revision, annotations);
- in Redis: warm sets per revision, `active_set`, `podowner`, `pod` metadata, `session`→pod, the current and canary revision keys, demand counters, and the `demand` and `ready` pub/sub channels.

The two copies drift. Most of the fixes in the 2026-11-24..28 reviews treat a symptom of that drift:

- ghost warm entries;
- leaked `maxAgents` slots after a failed label patch;
- pods still labelled ACTIVE being re-exposed;
- the Operator re-registering a pod the Gateway had just claimed;
- rebuilding `active_set` after Redis lost its data (`hydrated` marker);
- the Cooldown "returning" ghost exception;
- a Redis release-retry queue.

Keeping a second, writable copy of cluster state outside the API server is unusual for a controller. Agones, agent-sandbox, kube-scheduler, ReplicaSet, Knative and KEDA all keep that state in the API objects. They read it from a watch cache and write it with optimistic concurrency.

## Decision

**The pods are the pool.** A pod's state label is the only record of its state. Every transition is a conditional write on that label. Redis no longer holds any pool state. The Operator no longer uses Redis at all.

| Concern | Today (Redis) | New (Kubernetes-native) | Reference |
|---|---|---|---|
| Know which pods are warm | Warm `SET` per revision, kept in sync by the Operator | Gateway **watch cache** of managed pods (one list+watch per served namespace, bookmarks, re-list on 410), indexed by `(ns, agent, revision, state)` and by session id | Agones allocator cache; client-go informers |
| Claim a warm pod | Lua `SPOP`, then an unconditional label merge patch, with rollback | One **JSON Patch**: `test` state=`warm` and revision, then set `active`, the session-id label and annotations. A failed `test` (422) means another replica won, so try the next candidate. Candidates are tried in random order to spread contention between replicas. | Kubernetes JSON Patch `test`; Agones (update on the cached copy, never re-add a lost pod); agent-sandbox adoption |
| `maxAgents` cap | `SCARD active_set` in Lua | The Operator already creates pods only within headroom (`warm + pending ≤ maxAgents − active − draining`), so claims cannot exceed the cap. The Gateway also returns a prompt **429** when its cache shows `active + draining ≥ maxAgents`. | Agones Fleet `maxReplicas` (cap enforced when pods are created, not at allocation) |
| Cold-start demand (Gateway → Operator) | `INCR` counters and a `voiceplane:demand` pub/sub message | Each Gateway keeps waiter counts in memory per `(ns, agent, revision)`, served at `GET /internal/pool/demand` (HMAC-signed). The leader Operator polls each Gateway pod every `demandPollSeconds` (default 1 s) and reconciles agents whose demand changed. A crashed Gateway's demand disappears along with its requests. | KEDA HTTP add-on queue pinger; Knative activator → autoscaler stats (demand stays out of the API server) |
| Pod-ready wakeup (Operator → Gateway) | `voiceplane:ready:*` pub/sub | The Gateway's own pod watch sees the `pending→warm` flip and wakes waiters for that agent and revision. Each wait is bounded by `coldStartTimeoutSeconds`. The 503 when there are too many waiters is kept. | KEDA `ReadyEndpointsCache`; Knative activator |
| Session → pod lookup (proxy, stop, transfer, DTMF) | `voiceplane:session:{id}` | The cache's session-id index, when exactly one cached pod carries the session label. On a miss (watch lag on another replica), or when two pods carry it (see below), the Gateway reads the pod named in the `SessionRecord` once and checks its session label. | client-go indexers |
| Release / Cooldown reuse | Lua compare-and-delete on owner, then a label patch | JSON Patch: `test` session-id=`sid` and the cached state, then `terminated`. For reuse it sets `warm` plus `cooldown-until` instead. A late or duplicate release fails the `test`, so it cannot free a pod that has been reused (no ABA). | Agones `SDK.Ready()` reuse; research §10 |
| Release failure retry | Redis hash `RELEASE_RETRY_KEY` | The existing reaper becomes **level-triggered** and also releases pods that are `active`/`draining` whose session is finished or unknown in the DB, or active but recorded on another pod (after the reaper grace period). It releases the pod it found, never the `SessionRecord`'s `podName`. | Controllers reconcile state instead of replaying queued events |
| Scale-down / old-revision warm pods | Lua remove-if-unclaimed, then delete with a `resourceVersion` precondition | First a conditional flip `warm→terminated` (or `pending→terminated`), then delete. If the Gateway claimed the pod first, the flip fails and the pod is left alone. No `resourceVersion` preconditions on pods: kubelet status writes would make them fail for no reason. | Agones deletes by update-to-Shutdown first; research §3 |
| Drain on new revision | Conditional `active→draining` (already) | Unchanged. The PDB, `safe-to-evict` and Runner readiness flip are unchanged. | Agones `allocationOverflow` |
| Current / canary revision | Redis keys written by the Operator | Computed from the agent spec the Gateway already reads (`compute_revision`, `_select_release_track`). The cold-start wait loop re-reads the spec and re-resolves the waiter's release track (stable, or canary falling back to stable once the canary is removed), so a rollout during a wait is picked up on either track. | — |

### Claim details that the table glosses over

- **Labels are not ownership.** Anyone who can create pods in a tenant namespace can label one like a warm agent pod, and claiming it would hand it the `/activate` payload (LiveKit token, callback token, SIP credentials). So a pod is a claim candidate only if an `ownerReference` of kind `VoiceAgent` names the agent's uid, the same check the Operator applies before it manages a pod. The uid comes from the VoiceAgent read the Gateway already makes at call setup (same short per-replica cache). An unknown uid matches no pod.
- **Pods deleted from outside the Operator.** Node drains, Cluster Autoscaler evictions (warm pods are `safe-to-evict: "true"`) and `kubectl delete` leave a pod labelled `warm` that has a `deletionTimestamp`, so `test state=warm` still passes. The claim therefore checks the **PATCH response**. If it shows `deletionTimestamp` set or Ready false, the Gateway flips the pod `active→terminated` (with a `test` on its own session) and tries the next candidate.
- **A 422 does not always mean we lost the race.** A failed `test` is 422, but so is a structurally bad patch.
    - Every path the claim writes already exists when the pod is created: the `labels` and `annotations` maps exist, and `add` is used for keys that may be absent.
    - The API server answers a JSON Patch that cannot be applied with 422 and a generic message. For a failed `test` on kind v1.37 the body was `reason: Invalid`, `message: "the server rejected our request due to an error in our request"`, `details: {}`. So the Gateway does not parse the message. After a 422 it re-reads the pod: if the pod is gone, or its state or revision no longer match what the `test` ops expected, another writer won (`lost_race`). If the tested values still hold, the patch itself was bad (`invalid_patch`): it is logged as an error and never passes silently as "no warm pods". Both are counted in `voiceplane_gateway_pod_claim_conflicts_total{reason}`, together with `gone` and `terminating`.
    - The `InMemoryK8s` fake applies patches with a real JSON Patch implementation, so tests catch bad patches.
- **Timeout or unknown result.** The Gateway GETs the pod. If its session label equals ours, the claim succeeded. Otherwise it is treated as lost.
- **Two pods labelled for one session.** Rare, but possible: the rollback of an unusable claimed pod (`_abandon_claim`) can fail, and a claim with an unknown result can land after the Gateway read the pod back and moved on to another one. The session-id index keeps every pod carrying the label. It answers only when there is exactly one. With two, neither "first labelled" nor "last labelled" is reliably the session's pod (the failed rollback labels the stale pod first, the late patch labels it last), so the lookup goes to the `SessionRecord`, which names the pod the call was activated on. The reaper releases the other pod after the grace period, even while the call is still active.
- **The 429 count mirrors the planner's `occupied`.** It counts pods in `active`/`draining` whose phase is not `Succeeded`/`Failed`, including ones already being deleted. After a live `maxAgents` decrease, excess warm pods can be claimed until the Operator's next pass removes them, so the cap is soft for that window. The same window exists today.

### What stays in Redis

Only short-lived keys that are not cluster state:

- rate limits;
- org concurrent-session quota reservations;
- JWT revocation;
- SAML request and replay IDs;
- one-time WebSocket tokens;
- the LiveKit lock;
- the reaper and RBAC-repair locks.

### Gateway watch cache

- **New module:** `voiceplane_gateway/pod_cache.py`. There is no asyncio informer for Python, and the `kubernetes_asyncio` watch gets 410 wrong, so we use our own list+watch, modelled on the official client's `SharedInformer`:
    - list with label selector `app.kubernetes.io/managed-by=voiceplane-operator`, then watch from the list's `resourceVersion` with `allowWatchBookmarks`;
    - on 410 or a failed watch, re-list and diff, emitting deletions for pods that vanished;
    - indexes by `(ns, agent, revision, state)` and by session id;
    - the Gateway writes the response of its own successful patch into the cache ("assume", as kube-scheduler and Agones do), so it does not pick the same pod again.
    - event handler: when a pod still labelled as serving a call (`active`/`draining` with a session id) is deleted or reaches phase `Failed`/`Succeeded`, the Gateway ends that session right away (`exit_reason: pod_deleted` / `pod_failed`). Every replica sees the event; `finish_session` lets exactly one finish it. The level-triggered reaper stays as the backstop for events missed while a watch was down.
- **Startup:** claims wait (bounded) for the first list to finish. `/readyz` reports `checks.podCache`.
- **Scope: per namespace, never cluster-wide.** A label selector filters what a watch returns, not what RBAC allows: a cluster-wide `list pods` grant lets a compromised, internet-facing Gateway read every pod spec (env values included) in the cluster. So the Gateway has no cluster-wide pod access. It reads pods only through its tenant Role, which the chart binds in the agents namespace and the Gateway binds in every tenant namespace it provisions.
    - The cache lists and watches the agents namespace and every `voiceplane.io/tenant=true` namespace, with a namespace watch (the Gateway already has cluster-wide `get/list/watch namespaces`). A namespace that appears starts its own pod list+watch. One that is deleted or loses the tenant label stops it, and its pods are dropped from the cache without ending their calls: a deleted namespace's pods were already reported by their own watch, since it stays Terminating until they are gone. The agents namespace is always watched.
    - Each namespace has its own resourceVersion. A watch resumes from the last version seen in that namespace, and a 410 re-lists and diffs only that namespace. The namespace watch has the same 410 handling and re-lists the namespace set.
    - The cache is synced once every namespace known at startup has been listed or has failed once. A new tenant whose RoleBinding does not exist yet gets 403 and is retried with backoff, without blocking the others.
    - Each watch holds an HTTP/1.1 connection, so watches use their own connection pool (no limit) instead of the 100-connection pool claims and patches use. Above a few hundred tenants, this is a few hundred long-lived connections to the API server per Gateway replica. That is acceptable at our scale. A shared, RBAC-scoped informer (or an aggregated pool API served by the Operator) is the escape hatch.

### Operator changes

- Delete `redis_sync.py`, the Redis client, the demand listener, the `active_set` rehydration and the ghost and cooldown-returning logic.
- Add `demand_poller.py`. The leader lists Gateway pods (component label, release namespace), polls `/internal/pool/demand`, keeps each Gateway's last answer for 3× the interval, and marks the agent dirty when its demand changes.
- Scale-down deletes become "conditional flip, then delete". Deletes of terminated, failed or expired pods stay unconditional.
- The fresh LIST per reconcile stays for now. It is correct, just more API reads than needed. Moving it to a watch cache with ReplicaSet-style expectations is a separate follow-up.
- The `maxDurationSeconds` watchdog deletes a session's pod only `MAX_DURATION_WATCHDOG_GRACE_SECONDS` (160 s) after `maxDurationSeconds`. It counts from `session-started-at`, which is set at claim, while the Runner's own timer starts at activation: for WebSocket/WebRTC that is after the client connects, up to 45 s later. After its timeout the Runner flushes the timeline, uploads the recording and calls back (about 100 s at most). So the Runner's own timeout fires first and the call ends as `timeout` with its final flush, not as `error/pod_deleted`. The delete keeps its uid precondition.

### Chart changes

- Gateway cluster role: no pod access (namespaces `watch` is already granted). Pod `get/list/watch/patch` stays in the tenant Role, bound per namespace.
- NetworkPolicy: allow Operator → Gateway `:8000` for the demand poll.
- Operator: drop the Redis env, Secret mounts and NetworkPolicy egress to Redis.

## Trade-offs we accept

- **One API write per claim and per release** instead of a Redis call. On a single-node kind cluster (2026-11-30, 2 Gateway replicas), warm claims took about 20–60 ms by `voiceplane_gateway_pod_claim_seconds` (a handful of samples, some including retries after a lost race). Over the tests after the Gateway rolling update the two replicas counted 9 `lost_race` and 0 `invalid_patch`. For comparison, agent-sandbox measures a p50 of 92 ms for its heavier multi-write claim. This fits inside the sub-200 ms warm start. Above roughly 100 claims/s it needs a load test and maybe a dedicated APF FlowSchema.
- **Contention between Gateway replicas.** Several replicas pick from the same view, and losers retry (Agones #4190). Random candidate order keeps this low at our scale. A single allocator is the escape hatch if it becomes a problem.
- **Cold-start demand reaches the Operator up to `demandPollSeconds` later.** That's ≤1 s added to a cold start that already takes seconds. Demand is not visible through `kubectl`; it is exported as a Gateway metric.
- **Cap semantics.** `maxAgents` now caps the agent's live pods, which is what the planner already did. During a rollout at the cap, draining pods hold slots until their calls end, as today.

## Upgrade

The Gateway and Operator must be upgraded together (same chart release).

- **During the rolling update:** old Gateway replicas see no warm pods in Redis, because the new Operator no longer registers them. Their claims fall back to the cold-start path, publish to a channel no one listens to, and can time out (504) until those replicas are replaced. Active calls are unaffected.
- This is a **breaking change**, accepted because there are no production installs yet. No compatibility bridge is shipped.
- **Leftover keys:** the old Redis pool keys (`voiceplane:{warm,pod,podowner,podclaimed_at,active_set,session,rev,canary_rev,demand_count,demand_rev,operator:hydrated}:*`) are ignored. They expire on their own or can be deleted with `redis-cli --scan --pattern 'voiceplane:<prefix>:*'`.
- **Rollback:** before rolling back to a Redis-based version, delete `voiceplane:operator:hydrated:*`. The old Operator then rebuilds `active_set` from the pod labels, so calls started under this version keep counting against `maxAgents`.

## Testing

- **Unit tests** (`tests/unit/test_pool_state_in_kubernetes.py` and the review-fix suites):
    - pod cache: list, watch events, older versions never overwrite newer ones, 410 re-list that drops pods deleted in the gap; per-namespace watches that follow tenant namespaces as they come and go, and a 410 in one namespace that re-lists only that one; a session index that does not flip to a second pod carrying the same session;
    - claims: 503 before the first list, a look-alike pod without the agent's ownerReference never claimed, a pod being deleted, an invalid patch counted as such, a timeout with an unknown result decided by reading the pod;
    - a duplicate or stale release never touches a reused pod (ABA), and a release after a drain;
    - `maxAgents` 429 from active and draining pods that have not exited;
    - cold-start demand, wakeup on the `warm` flip, timeout, and the session lookup fallback;
    - the signed demand endpoint and the poller (sums replicas, forgets silent ones);
    - Operator: flip-then-delete with uid preconditions, demand refresh before planning;
    - raw API responses raise on error statuses.
- **Integration tests:** the `InMemoryK8s` fake has a pod store that applies patches with a real JSON Patch library (generic 422 message, as the API server sends) and emits watch events. `register_warm_pod` creates a pod there. Two `PoolManager` replicas race for the same pods in `test_inbound_webhook_rejection_and_claim_races.py`.
- **E2E (`make kind-e2e`):** the warm pool, LiveKit `/start`, the proxy and the zero-downtime drain, plus a scale-to-zero cold start that must create and claim exactly one pod, and a check that `invalid_patch` stayed at zero.
- **E2E (`make kind-e2e-enterprise`, 2 Gateway replicas):** `test_kind_concurrent_claims_across_gateway_replicas` fires three concurrent starts (alternating replicas, addressed directly through port-forwards) at an agent with two warm pods, checks that every session got its own pod and that the pod's session label matches, then proxies each session through the *other* replica.

## Out of scope (follow-ups)

- An Operator watch cache with expectations, in place of the fresh LIST per reconcile.
- A ValidatingAdmissionPolicy that limits the Gateway's pod patches to the state, session label and annotation keys.
- Moving the reaper and RBAC-repair locks from Redis to Leases.
