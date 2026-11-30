# Kubernetes-as-source-of-truth for a warm-pod voice-agent pool: primary-source best practices

Researched 2026-11-29. Source code is cited at pinned commits (GitHub blob URLs). Two caveats on the pins:

- The kubernetes/kubernetes, knative/serving and kubernetes/website files were downloaded from `master`/`main` and then re-fetched at the pinned SHAs. A byte-for-byte `cmp` of the key files (controller_utils, replica_set, schedule_one, patch.go, retry util, the activator files, api-concepts) found them identical.
- Statements marked **Inference:** are my reasoning from the cited material. No source states them directly.

Pinned repos (link prefixes are spelled out in the reference list at the end):
agones `854d81dc`, kubernetes `ce9710e5`, website `d66f2f5c`, enhancements `a94b3030`, community `f9a22285`,
agent-sandbox `bc731ac9`, knative/serving `765a8351`, keda http-add-on `b734300d`, kopf `98b067dd`,
kubernetes_asyncio `bddc9afa`, kubernetes-client/python `2ea2c0a4`, controller-runtime `1e19b8e0`, autoscaler `2e584ee8`.

---

## 1. Agones (Fleet / GameServer / GameServerAllocation)

### 1.1 How allocation is made atomic, and how it scales
- **Per-process in-memory "ready cache", fed by an informer.** `AllocationCache` keeps a `sync.Map` of Ready/Allocated GameServers. It is updated from the GameServer informer's Update/Delete handlers, and it skips events whose `ResourceVersion` did not change ([ag-cache]).
- **Batching loop.** Requests go into a buffered channel (`pendingRequests`), and one goroutine (`ListenAndAllocate`) drains it ([ag-listen]):
    - It builds a sorted candidate list once per batch, picks a match, and removes it from the local list and from the cache (`RemoveGameServer`). If the cache entry is already gone, it returns `ErrConflictInGameServerSelection`.
    - It hands the pick to a pool of update workers.
    - It refreshes the list after `maxBatchBeforeRefresh = 100` picks, and sleeps `batchWaitTime` only when the queue is empty ([ag-const]).
    - The default wait is `500ms` (`allocation-batch-wait-time`) ([ag-main], [ag-gsa-doc]).
- **Commit = optimistic-concurrency Update of the cached object.** The worker mutates a DeepCopy of the cached GameServer (`Status.State = Allocated`, labels and annotations from `MetaPatch`, a `agones.dev/last-allocated` timestamp, counter/list actions). It then calls `GameServers(ns).Update(...)`. The copy carries the cached `resourceVersion`, so a stale pick fails with 409 ([ag-apply]).
    - On a **409** the GameServer is *not* put back in the cache ("the cache is no longer up to date, and we should wait for it to get updated with fresh info").
    - On other errors it is put back. On success the *server response* is written into the cache ("assume" of its own write) ([ag-workers]).
- **Retry.** The whole allocate call is retried with `allocationRetry = {Steps:5, Duration:10ms, Factor:1.0, Jitter:0.1}` (the same as client-go `retry.DefaultRetry`) ([ag-const], [cg-retry]). If retries are exhausted on a non-"no GameServer" error, the cache is resynced (`allocationCache.Resync()`) ([ag-local]).
- **Multiple allocator replicas contend.** Agones issue #4190 says that with ≥2 allocator replicas, "the allocator compete to update the same server CRD thus generating update failures and many retries", which spreads sessions and raises allocation time. It also says one allocator with tuned batching "gives better results" but weakens HA ([ag-4190]).
    - The response is the **ProcessorAllocator** (dev feature gate, default off) ([ag-features]). It is a separate `processor` binary. Leader election is off by default in the binary (`leader-election` default `false`), and the Helm chart sets `LEADER_ELECTION=true` when `processor.replicas > 1` ([ag-proc-main], [ag-proc-tpl]). Allocator and extensions pods become *processor clients* that batch requests and stream them over gRPC to the single active processor, which allocates and returns `BatchResponse`s ([ag-proc-doc]).
    - Helm defaults: `processor.replicas: 2`, `maxBatchSize: 100`, `pullInterval: 200ms`, `allocationBatchWaitTime: 50ms` ([ag-values]).
- **Published throughput numbers: none found.** The docs give the batching trade-offs qualitatively ([ag-gsa-doc]), and the load-test README only shows how to drive load ([ag-load]). The default client throttle is `apiServerQPS 400 / burst 500` for the controller, allocator and extensions ([ag-helm]).

### 1.2 How rolling updates and scale-down avoid Allocated servers
- **Allocated and Reserved are never deletion candidates.** `computeReconciliationAction` counts them first ("pass 1 - count allocated/reserved servers only, since those can't be touched") and only adds other states to `potentialDeletions` ([ag-gss-compute]).
- **Deletion is a CAS state flip, not a DELETE.** `deleteGameServers` sets `Status.State = Shutdown` on a copy of the *cached* object and calls `Update`. The GameServer controller then deletes it ([ag-gss-delete]).
    - **Inference:** because the cached `resourceVersion` rides along, a GameServer that the allocator just moved to Allocated makes this Update return 409. That 409 is what stops scale-down from killing a freshly allocated server.
- **Local expectations overlay.** `gameServerStateCache` records objects this process created (`pendingCreation`) or shut down (`pendingDeletion`) and merges them into the lister output on each sync (`reconcileWithUpdatedServerList`). This compensates "for latency due to eventual consistency between client actions and K8s API server" ([ag-gss-statecache]). It is a *named-object* variant of ReplicaSet expectations (see §2).
- **Rollout strategies** ([ag-fleet-upd]):
    - `RollingUpdate` (`maxSurge`, `maxUnavailable`) adds new GameServers and shuts down old *non-Allocated* ones, and waits for new ones to be Ready.
    - `Recreate` shuts down all non-Allocated GameServers.
    - With two Fleets, `GameServerAllocation.spec.selectors` takes an ordered preference list (prefer `v2`, fall back to `v1`).
- **Telling Allocated servers about a rollout: `Fleet.spec.allocationOverflow`.** When an update or resize leaves a GameServerSet with more Allocated GameServers than its `replicas`, Agones applies user-defined labels and annotations to the overflow GameServers. The game process can react through `SDK.WatchGameServer()`, or the labels can drop the server out of allocation selectors ([ag-fleet-upd], [ag-fleet-ref]).

### 1.3 How a game server returns to Ready or shuts down (SDK)
- `SDK.Ready()` marks the server Ready. Calling it again on an Allocated server returns it to the pool for reuse, and the game must reset itself to a zero state ([ag-sdk], [ag-reuse]).
- `SDK.Shutdown()` sets state `Shutdown`, after which the pod is terminated ([ag-sdk]).
- `SDK.Reserve(seconds)` protects a server from scale-down without counting as Allocated ([ag-sdk]).
- The sidecar writes state with a **JSON Patch whose first op is `{"op":"test","path":"/metadata/resourceVersion","value":<rv>}`**, so "the GameServers.Patch() operation [fails] if the Game Server has been updated" ([ag-gs-patch], [ag-sdkserver]).

### 1.4 Fleet autoscaling (Buffer policy)
- `applyBufferPolicy`: `replicas = Status.AllocatedReplicas + bufferSize`. For a percentage, `ceil(allocated*100/(100-pct))`. The result is clamped to `[minReplicas, maxReplicas]` ([ag-fas-code]).
- The autoscaler is evaluated on a `sync.fixedInterval.seconds` (example: 30 s) ([ag-fas-ref]).
- **Inference:** the hard ceiling on concurrency is `maxReplicas`. It is enforced on the *create* side by one controller, not at allocation time.

### 1.5 Counters, Lists and player capacity
- `GameServerAllocation.spec.counters` and `spec.lists` mutate counts atomically *with* the allocation Update ([ag-cl-guide], [ag-apply]).
- Exceeding capacity does **not** fail the allocation ("the allocation will succeed, but the Counter or List values will not be updated"). Capacity must be enforced through allocation *filters* ([ag-cl-guide]).
- The SDK batches counter and list writes every 1 s ([ag-sdk]).
- **Inference:** this is per-server capacity (rooms per server), not a fleet-wide concurrency cap. For one session per pod it adds nothing beyond `Ready → Allocated`.

---

## 2. ReplicaSet/Job "expectations" and the newer RV-based staleness gate

### 2.1 `ControllerExpectations` (pkg/controller)
- The doc comment ([k-exp-doc]):
    - "Expectations are a way for controllers to tell the controller manager what they expect".
    - Implementation: "pair of atomic counters to track controllee's creation/deletion" in a TTL store.
    - "Once set expectations can only be lowered".
    - "A controller isn't synced till its expectations are either fulfilled, or expire".
- `ExpectationsTimeout = 5 * time.Minute` ([k-exp-timeout]). `SatisfiedExpectations` returns true when the expectations are fulfilled, have expired, or were never set ([k-exp-sat]).
- `UIDTrackingControllerExpectations` remembers *which* pod keys are expected to be deleted. That way a deletion seen first as a `deletionTimestamp` update and later as a DELETE is counted exactly once ([k-exp-uid]).
- **The ReplicaSet algorithm** ([k-rs-manage], [k-rs-sync]):
    1. `rsNeedsSync := expectations.SatisfiedExpectations(key)`. If false, skip `manageReplicas` and only update status.
    2. To scale up: `ExpectCreations(key, diff)` **before** issuing creates (`diff` is capped by `burstReplicas = 500`). Creates go out in `slowStartBatch` (1, 2, 4, …). For every create that was skipped or failed, call `CreationObserved` so that count is not waited for.
    3. To scale down: `ExpectDeletions(key, podKeys)` before the deletes. On a failed delete, call `DeletionObserved`.
    4. The pod informer's Add and Delete handlers call `CreationObserved` and `DeletionObserved` ([k-rs-handlers]).

### 2.2 KEP-5647 "stale controller handling" (read-your-writes by resourceVersion)
- The ReplicaSet controller now also wraps each sync in `consistencyStore.EnsureReady(rs)` ([k-rs-cs], [k-rs-ensure]):
    - After each pod write it records `WroteAt(owner, podResourceVersion)`.
    - It refuses to reconcile until the informer store's `LastStoreSyncResourceVersion()` is ≥ the written RV, comparing with `resourceversion.CompareResourceVersion` ([cg-consistency]).
    - If the store has not synced yet, it "fail[s] in the safe direction".
- Status: feature gate `StaleControllerConsistencyReplicaSet` is **Beta, default on, in 1.36** in `kube_features.go` ([k-features]), while the KEP's `kep.yaml` says `stage: beta`, `latest-milestone: v1.37` ([kep5647-yaml]). The KEP adds a `BookmarkFunc` to informer handlers so bookmarks advance the observed RV ([kep5647]).
- **Resource-version ordering.**
    - api-conventions still says the RV "MUST be treated as opaque" ([conv-cc]).
    - api-concepts now says RVs "are orderable as monotonically increasing integers within the same resource type" ([concepts-rv]).
    - KEP-5504 "comparable resource version" made that ordering a client-visible guarantee and is `stable` in v1.35 ([kep5504], [kep5504-yaml]).
    - **Inference:** rely on integer comparison only on clusters ≥1.35.
- **Bookmarks are not guaranteed.** "You shouldn't assume bookmarks are returned at any specific interval, nor can clients assume that the API server will send any `BOOKMARK` event even when requested" ([concepts-bm]). Any RV gate needs a timeout fallback, as expectations have.

### 2.3 Recommendation for "fresh LIST every reconcile"
- **Inference:** replace the LIST with an informer-style cache plus *either* of these:
    - (a) Agones-style named overlays: `pending_create[name]` and `pending_delete[name]`, cleared when the watch shows the object, with a TTL.
    - (b) A KEP-5647-style gate: keep `max_written_rv[pool]` and do not run scale decisions until `last_seen_rv(pods watch)` is ≥ it (from events or bookmarks), with a timeout of a few seconds.
- (a) is cluster-version independent. (b) is simpler and also covers label PATCHes made by *other* actors, but it needs ≥1.35 for guaranteed RV ordering.
- Either way, keep the scale-*up* decision in a single writer (see §10, maxAgents).

---

## 3. Optimistic concurrency on the API server

### 3.1 Preconditions available

| Mechanism | Wire form | Failure | Source |
|---|---|---|---|
| Update (PUT) with `metadata.resourceVersion` | full object | **409 Conflict** (`OptimisticLockErrorMsg`) | [conv-cc], [k-store] |
| Merge/strategic patch that *contains* `metadata.resourceVersion` | e.g. controller-runtime `MergeFromWithOptimisticLock` | **409**: the patched object's RV ≠ current RV | [cr-patch], [k-store] |
| JSON Patch `test` op (any path, including `/metadata/resourceVersion`) | `application/json-patch+json` | **422 Unprocessable Entity**: `patchObj.Apply` error, wrapped as `NewGenericServerResponse(http.StatusUnprocessableEntity…)` | [k-patch], [concepts-patch] |
| `DeleteOptions.preconditions` `{uid, resourceVersion}` | DELETE body | 409 on mismatch (`InterpretDeleteError`: `IsInvalidObj` → `NewConflict`) | [k-meta-precond], [k-storeerr] |
| Binding subresource (`pods/binding`) | POST | 409: "pod … is already assigned to node" | [k-binding] |

- **A patch without a precondition is last-writer-wins.** The apiserver re-applies the patch to the current object inside `GuaranteedUpdate` ([k-patch-apply]). api-concepts: "Clients that need effective detection of lost updates should consider making their request conditional on the existing `resourceVersion` (either HTTP PUT or HTTP PATCH)" ([concepts-patch]).
- **Value-scoped CAS.** api-concepts, on JSON Patch: "you can increment a counter without reading it if the existing value matches what you expect… with no lost update risk, even if the object has changed in other ways since you last wrote to it" ([concepts-jsonpatch]).
    - **Inference: this is the key property for Pods.** The kubelet writes `status` on the same object, so its RV changes when readiness flips, which is exactly when a pod becomes warm. An RV precondition would spuriously 409 against a cached copy. A `test` on the state label does not.
    - Escaping: in JSON Pointer, `/` in a label key becomes `~1` (`/metadata/labels/example.com~1state`).
- **Server-side apply (SSA).**
    - "Server-Side Apply does not work at all for field changes that depend on a current value of the object" ([concepts-ssa]).
    - Its conflict model is about *field managers*, not values. Controllers are told to "always force conflicts on objects that they own" ([ssa]).
    - **Inference:** SSA is unsuitable for a contended claim (two Gateways applying `state=active` under different managers produce a manager conflict, not a value test, and with `force` both succeed). It is fine for operator-owned spec fields.
- **Retries.**
    - `retry.RetryOnConflict(backoff, fn)` retries only `IsConflict`. `DefaultRetry = {Steps:5, 10ms, Factor 1.0, Jitter 0.1}` is "for a conflict where multiple clients are making changes to the same resource". `DefaultBackoff = {Steps:4, 10ms, Factor 5.0}` is for unrelated changes to an object under active management ([cg-retry]).
    - The documented loop re-GETs inside `fn` on every attempt ([cg-retry]). The conventions say: on conflict, "GET the resource again, apply the changes afresh, and try submitting again" ([conv-cc]).
    - agent-sandbox found that `RetryOnConflict` can mask a context cancellation as success. Its wrapper `retryOnConflictKeepingAttemptErr` keeps the last attempt's error ([as-retry]).
    - **Inference:** for a *claim*, retrying the same pod is usually wrong. On 422/409, pick another candidate (Agones's "don't put it back" rule, [ag-workers]).

### 3.2 kube-scheduler bind and the assume cache
- **The scheduling cycle is synchronous; binding is asynchronous.**
    - `schedulingCycle` → `AssumeAndReserveInCache`: the pod is "assumed" onto the node in the scheduler's in-memory cache, so the next pod sees the capacity as used.
    - Then `go sched.runBindingCycle(...)` ([k-sched-one]).
    - If Permit rejects or the binding fails, `UnreserveAndForgetFromCache` → `ForgetPod` undoes the assumption ([k-sched-one], [k-sched-cache-if]).
- Cache state machine: `Initial --Assume--> Assumed --Add--> Added`, with `Assumed --Forget--> Initial` ([k-sched-cache-if]). Only `AssumePod`, `ForgetPod` and `RemoveAssumedPod` are present at this commit; I found no assume-TTL/expiry code on master, so I don't describe one.
- **Bind** is `POST pods/{name}/binding` with a `v1.Binding` carrying the pod UID ([k-defaultbinder]). Server side, `setPodNodeAndMetadata` runs a `GuaranteedUpdate` with UID/RV preconditions. If `spec.nodeName` is already set it errors, and the error becomes a 409 Conflict ([k-binding]).
- **Inference:** the scheduler is a *single active writer* (leader-elected) that uses assume for its own in-flight decisions, plus a server-side "field must be empty" predicate as the final arbiter. That is the same shape as "assume claim locally, JSON-Patch `test state==warm`".

---

## 4. agent-sandbox: SandboxClaim adopting a warm Sandbox

Source: `extensions/controllers/sandboxclaim_controller.go` ([as-adopt]).

- **Candidate source.** An in-memory `WarmSandboxQueue` per pool. A key is popped (`GetWithStrategy`), and the Sandbox is read and checked by `verifySandboxCandidate` and `isAdoptable`. `isAdoptable` requires: not deleting, the warm-pool label present, the template-hash label present, and controller ownerRef group/kind == `SandboxWarmPool` ([as-adoptable]). Non-ready or stale candidates are re-queued.
- **Step 1, record intent on the claim:** `claim.Annotations[AssignedSandboxNameAnnotation] = adopted.Name`, then `r.Update(ctx, claim)`. This is an Update, so the claim's RV is the precondition ("Update claim to record adoption (optimistic lock)").
    - On 409 it re-reads from the API reader and retries (`retryAdoptionAnnotation`), checking that no other sandbox was assigned in the meantime ([as-adopt], [as-retry]).
- **Step 2, the atomic claim on the Sandbox:** `completeAdoption` mutates a copy and calls `r.Patch(ctx, adopted, client.MergeFromWithOptions(originalAdopted, client.MergeFromWithOptimisticLock{}))` ([as-complete]). The mutation:
    - removes the warm-pool and template-hash labels;
    - sets `launch-type=warm`;
    - strips the pool's `cluster-autoscaler.kubernetes.io/safe-to-evict: "true"`;
    - **replaces `ownerReferences` with a controller ref to the SandboxClaim**;
    - adds claim identity labels.

    The merge patch carries the cached `resourceVersion`, so it fails with 409 if anyone touched the Sandbox ("a transfer computed from a stale base is rejected instead of silently re-transferring an already-adopted sandbox").
- **Recovery.** After a 404/409 in step 2, the controller never moves to another candidate ("The annotation is already committed: never move on to another candidate; resolve THIS assignment authoritatively"). `resolveAdoptionCompletion` re-reads and checks whether the Sandbox is now controlled by this claim ([as-adopt], [as-resolve]).
- **Single writer.** controller-runtime leader election is behind the `--leader-elect` flag (default `true`; the shipped manifests pass `--leader-elect=true`; `LeaderElectionID: a3317529.agent-sandbox.x-k8s.io`) ([as-le], [as-le-flag]). **Inference:** in the default deployment, contention is between one process's workers.
- **Refill uses expectations.** `warmPoolExpectations` gate creates per pool until the ADD events arrive, with a 5 min fallback ([as-perf], [as-wp-exp]).

---

## 5. Request-path scale-from-zero wakeups without a message bus

### 5.1 Knative activator
- **Learning about endpoints.**
    - It uses a **core/v1 Endpoints informer** (not EndpointSlices), filtered to the revision's *private* service (`LabelExistsFilterFunc(serving.RevisionUID)` and `networking.ServiceTypeKey=Private`) ([kn-rb-inf]).
    - Plus **active probing** of pod IPs through queue-proxy: `probeFrequency = 200ms`, `probeTimeout = 300ms`. A pod counts as ready once probed, optionally before Kubernetes marks it Ready (`enableProbeOptimisation`) ([kn-rb-probe]).
    - The Endpoints API is deprecated as of 1.33 ([ep-dep]).
- **Waiting.** With `containerConcurrency == 0`, the revision uses an `infiniteBreaker`: a capacity flag (0 or 1) plus a `broadcast` channel that is *closed* when capacity goes from 0 to 1. `Maybe(ctx)` waits on that channel or on `ctx.Done()` ([kn-thr-ib]). Finite concurrency uses a queue of depth `breakerQueueDepth = 10000`. Overflow returns `ErrRequestQueueFull` → **503** ([kn-thr-const], [kn-handler]).
- **Bounding the wait.** The handler chain wraps the activator in `NewTimeoutHandler` using the Revision's `timeoutSeconds`, `responseStartTimeoutSeconds` and `idleTimeoutSeconds`. On `DeadlineExceeded` the activator returns 503 ([kn-main-timeout], [kn-handler]).
- **Demand signal, operator direction.** The first request for a revision synthesises an immediate `StatMessage` "to trigger an immediate scale-from-0" ([kn-cr-first]). Stats travel over a **WebSocket** to the autoscaler service (`NewDurableSendingConnection`), not through the K8s API ([kn-main-ws]).

### 5.2 KEDA HTTP add-on interceptor
- **Learning about endpoints.** A controller-runtime **EndpointSlice informer** feeds `ReadyEndpointsCache` ([keda-rec-inf]). Per service it keeps an immutable snapshot (`ready`, ready pod IP:port), swapped atomically. It also has a broadcast channel that "is closed on a ready-state transition … then replaced with a fresh one" ([keda-rec]).
- **Waiting.** `WaitForReady(ctx)`:
    1. Fast-path check.
    2. Take the current channel, then **re-check** ("close the race window").
    3. Wait on the channel or `ctx.Done()`; after each broadcast, re-check, take the new channel and re-check again ([keda-rec]).
- **Bounding the wait.** `KEDA_HTTP_READINESS_TIMEOUT` (default 0 = bounded only by the request context). It defaults to 30 s if a fallback service is configured, and can be overridden per route by `spec.timeouts.readiness`. On timeout the interceptor returns **504** (502 for other errors) ([keda-timeouts], [keda-resolver]). It also caps pending requests (`KEDA_HTTP_COLD_START_MAX_PENDING_REQUESTS`) ([keda-serving]).
- **Demand signal.** Interceptors keep in-memory counts. The external scaler *polls* every interceptor pod (`queuePinger` "fetch their pending queue counts, and aggregate"), and KEDA reads them through `IsActive` and `StreamIsActive` ([keda-pinger], [keda-handlers]).
- **Takeaway: neither system puts demand in the Kubernetes API.** Knative pushes over a WebSocket; KEDA's scaler pulls over HTTP. Only claim-object designs (agent-sandbox `SandboxClaim`, Agones `GameServerAllocation`) use the API.

---

## 6. Session→pod lookups without an external KV

- **client-go.** `cache.Indexer` gives `Indexers map[string]IndexFunc`, `AddIndexers`, `ByIndex(indexName, value)` and `IndexKeys` ([cg-index]). controller-runtime exposes `FieldIndexer`, so field-selector-style lookups can be served from the cache ([cr-iface]).
- **kopf.**
    - `@kopf.index('pods')` returns `{key: value}`, aggregated over all objects into a read-only `kopf.Index` mapping. Entries are removed when an object is deleted or stops matching filters.
    - Indexes are guaranteed "fully populated before any other resource-related handlers are invoked", but not for startup, probe or other operator-level handlers ([kopf-idx]).
    - Indexes are in-memory only and rebuilt on restart ([kopf-idx], via ctx7 `/nolar/kopf`).
- **Inference:**
    - A kopf index lives in the *operator* process. The FastAPI Gateway is a separate process, so it needs its own list+watch cache with a `session_id → pod` dict.
    - Put the session ID in the **same PATCH** as the state flip, so the cache can never show `active` without an owner.
    - Label values are ≤63 chars ([labels]). A label also enables a server-side fallback (`GET pods?labelSelector=<session-key>=<id>`) when another Gateway replica's cache is lagging. Annotations have no 63-char limit but cannot be selected server-side.

---

## 7. Graceful draining of long-lived connections

- **PDBs only guard the Eviction API.** "deleting deployments or pods bypasses Pod Disruption Budgets". Tools "respect PodDisruptionBudgets by calling the Eviction API" ([disruptions]). **Inference:** a PDB protects calls from `kubectl drain`, node upgrades and Cluster Autoscaler. It does **not** protect them from your own operator's DELETE, which must be gated by the state CAS.
- **Cluster Autoscaler.**
    - The pod annotation `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"` blocks scale-down of the node. `"true"` allows eviction of otherwise-blocking pods ([ca-faq]).
    - CA gives at most 10 min graceful termination by default (`--max-graceful-termination-sec=600`) ([ca-faq-grace], [ca-faq-flag]).
- **Termination sequence.** On delete, the kubelet runs `preStop`, then sends TERM. If the hook is still running when the grace period ends, it gets a one-off 2 s extension, then KILL ([pod-term]).
    - Terminating endpoints stay in EndpointSlices with `ready=false`, and `serving` shows actual readiness ([pod-term]).
    - **Inference:** set `terminationGracePeriodSeconds` ≥ the maximum call length plus cleanup. Make the process (or `preStop`) wait for the active call to end, not a fixed sleep.
- **Agones' approach** ([ag-disrupt], [ag-pdb]):
    - `GameServer.spec.eviction.safe` takes `Never` (default), `OnUpgrade` or `Always`.
    - It maps onto the `safe-to-evict` annotation plus a label `agones.dev/safe-to-evict`. With the label set to `false`, pods are selected by the PDB `agones-gameserver-safe-to-evict-false` with `maxUnavailable: 0%`.
    - Agones notes that ten minutes is CA's limit, and that GKE ignores PDBs for node upgrades after about 1 h.
    - If TERM arrives before `SDK.Shutdown()`, the SDK sidecar stays alive for the grace period ([ag-sdk]).
- agent-sandbox strips the pool's `safe-to-evict: "true"` on adoption, "so the adopted sandbox is protected from autoscaler scale-downs now that it hosts active state" ([as-complete]).

---

## 8. Python specifics

### 8.1 kopf
- **Watching.** Kopf lists (or uses `sendInitialEvents=true` + `resourceVersionMatch=NotOlderThan` when `settings.watching.initial_streaming`), then watches with `allowWatchBookmarks=true` and the last seen RV. On a `410` ERROR event it "restart[s] the watch-stream", which re-lists ([kopf-watch], [kopf-watch-params], [kopf-cfg]).
    - **Inference from the code:** after a re-list, kopf does not synthesise DELETED events for objects that vanished during the gap. The list replays objects as `type=None` events, and I found no deleted-set diff. Index entries for pods deleted during a 410 gap may therefore persist until the operator restarts. Test this before relying on kopf indexes for GC.
- **Server-side filters.** `settings.watching.label_selectors` and `field_selectors` ([kopf-cfg]). Use them to scope the pod watch.
- **Peering is not lease-based leader election.**
    - Operators exchange keep-alives (every 60 s by default) on a `KopfPeering` object. Lower-priority instances pause. **Equal priorities make all instances freeze**.
    - For HA, the docs suggest `--priority=$RANDOM` ([kopf-peer]).
    - With the alpha `ShardedListAndWatch` (K8s ≥1.36), same-priority instances can split work through `shard_selectors` ([kopf-peer], [kopf-cfg]).
    - **Inference:** failover takes on the order of the keep-alive interval, and there is no fencing. Correctness should therefore rest on API CAS, not on "only one operator runs". kubernetes_asyncio ships a `leaderelection` package with a `LeaseLock` if a real Lease is wanted ([ka-le]).
- **The "operator's own state".** "Kopf does not have any database. It stores all the information directly on the objects", in `kopf.zalando.org/last-handled-configuration` and per-handler progress annotations or `status.kopf.progress` ([kopf-cont]). The high-level `on.create/update/delete` handlers "track state" ([kopf-crit]).
    - **Inference:** don't put high-level kopf handlers on *Pods*. Each one adds pod PATCHes (RV churn plus API load). Use `@kopf.index`, `@kopf.on.event`, timers and daemons, which kopf calls "direct equivalents of the Go/Kubernetes operator concepts used in level-based triggering" ([kopf-crit]).
- **Timers and daemons.** Timers have `interval`, `idle`, `initial_delay` and `sharp` ([kopf-timers]). Daemons are per-object long-running tasks with a `stopped` flag and `cancellation_timeout` ([kopf-daemons]). Level-based reconciliation via timers and daemons is described in [kopf-recon].

### 8.2 kubernetes_asyncio
- **`Watch.stream` and 410.** It tracks `resource_version` from events *and* from BOOKMARKs ([ka-watch-unmarshal]). A `410` raises `ApiException(410)`. With no `timeout_seconds` it "retr[ies] 410 error only once" by reconnecting with the **same** RV, and then raises ([ka-watch-next]). **Inference:** that retry cannot succeed. The caller must catch 410, re-LIST, diff, and resume.
- **No client-side QPS limiter** was found. The aiohttp connector is capped by `connection_pool_maxsize = 100` ([ka-cfg], [ka-rest]). By contrast, Go's client-go defaults are `QPS 5 / Burst 10` ([cg-config]).
- **JSON Patch.** Passing a Python `list` as the body of `patch_namespaced_pod` selects `application/json-patch+json` ([ka-ct]).
- **Python informers that exist.** I checked only kubernetes_asyncio and the official sync client, not other libraries. kubernetes_asyncio has **no informer or shared cache** at `bddc9afa` (repo grep). The *sync* official client added `kubernetes.informer.SharedInformer` in Feb 2026 ([py-informer]):
    - It is thread-based, with an `ObjectCache` and no indexers.
    - On (re)list it fires DELETED for items that vanished, and on 410 it resets the RV and re-lists.
    - It requests bookmarks and backs off exponentially.
    - **Inference:** this is the best reference to port to asyncio. A hand-rolled asyncio list+watch (re-list on 410, bookmarks, deleted-set diff, synced flag, indexes) is the norm.

---

## 9. API server load

- **Default APF classification.** A ServiceAccount's traffic matches the `service-accounts` FlowSchema and lands in `workload-low`, shared with every other SA. Seats are `shares / Σshares × (max-requests-inflight + max-mutating-requests-inflight)`. Overload produces queueing, then **429** ([apf], [as-apf]).
- **agent-sandbox published numbers** ([as-perf]). Each claim does several writes (claim Update, Sandbox patch, claim status, pod patch):

    | Scenario | Result |
    |---|---|
    | Burst warm adoption | ~300 claims/s per cluster at p90 ≤ 200 ms (3,600 claims in 12 s from a 3,700-replica pool) |
    | Sustained 45/s Poisson across 4 pools (kops, k8s 1.35.6, e2-standard-16 control plane) | p50 92 ms, p90 182 ms, p99 376 ms |
    | Sustained per-pool refill | ~70–85 sandboxes/s, bounded partly by kube-scheduler's default `--kube-api-qps=50` |
    | 300-claim burst + 45/s × 60 s | 2,953 pod PATCHes and 5,447 optimistic 409s |

    - Recommended: shard pools above ~30 claims/s, pace refill with a token bucket, use separate watch connections, and apply an APF overlay with a non-lendable "critical" level for claim writes. Their sizing rule is `seats(critical) ≥ 2× demand high watermark` ([as-apf]).
- **SIG-Scalability SLO.** Mutating single-object call latency p99 ≤ 1 s per (resource, verb), in a default installation ([slos]).
- **What this says about 50–300 claims/s.** I found **no primary source for sustained ~300 pod-label PATCH/s**. agent-sandbox's 300/s burst on a dedicated control plane is the closest data point. **Inference:**
    - A single small JSON Patch per claim is at the same order as one of agent-sandbox's per-claim writes, so 50 claims/s looks plausible on a default control plane.
    - At 300/s, count *all* pod writes: claim + release + reset + creates + kubelet status. Every PATCH also fans out a MODIFIED event to every pod watcher.
    - Load-test with a dedicated FlowSchema and PriorityLevel for the Gateway's claim PATCHes.
    - Scope every pod watch by label selector.
    - Do not select a Service on the state label: every flip would churn EndpointSlices.

---

## 10. Recommended design for our case

Shared mechanics (**Inference** throughout, grounded in the sections above):

- **State label as the CAS register.** Use one label, e.g. `voice.example/state`. Every transition is a JSON Patch whose first op is `test` on the expected state value. Where the transition belongs to a session, add a second `test` on the session annotation or label. Failure is **422** (not 409) ([k-patch]), and the caller must branch on it.
- **Every writer must be conditional.** That covers claim, release, reset, drain, scale-down, self-release and GC. A single unconditional writer breaks the CAS for everyone.
- **Pod deletion.** Delete only *after* a successful CAS into `draining` or `terminated`, with `preconditions.uid` ([k-meta-precond]). Do not use an RV precondition on Pods: kubelet status writes would cause spurious 409s.
- **Caches.** Both the Gateway and the operator run label-scoped list+watch caches (§8.2). Each writes its own successful PATCH response back into its cache (Agones `AddGameServer` "assume", [ag-workers]) so it doesn't re-pick the same pod.

### Warm claim (Gateway)
- Pick from the local cache a pod with `state=warm`, the agent's current revision, and Ready. Remove it locally (Agones `RemoveGameServer`). Then send one PATCH:
    ```json
    [{"op":"test","path":"/metadata/labels/voice.example~1state","value":"warm"},
     {"op":"replace","path":"/metadata/labels/voice.example~1state","value":"active"},
     {"op":"add","path":"/metadata/labels/voice.example~1session","value":"<sid>"},
     {"op":"add","path":"/metadata/annotations/voice.example~1claimed-at","value":"<ts>"}]
    ```
- Any `patchObj.Apply` error is a 422, not only a failed `test` ([k-patch]). An `add` under `/metadata/annotations/…` also fails if the pod has no `annotations` map (RFC 6902: the parent must exist). So the operator must create pods with both maps present, and a 422 whose message is not a test failure must be classified by re-reading the pod.
- On a test-failure 422, try the next candidate; don't re-add the pod (Agones rule). On a timeout or unknown result, GET the pod and compare the session label (agent-sandbox `resolveAdoptionCompletion`).
- Trade-offs:
    - Several Gateway replicas pick from the same view, and conflicts grow with replicas × rate (Agones #4190). Mitigate by starting at a random point or applying a per-replica hash order to the candidate list. If conflicts dominate, move to a single allocator per agent shard (Agones processor).
    - Gateway RBAC needs `patch pods`. Constrain it with a ValidatingAdmissionPolicy (CEL on `object`/`oldObject`) so the Gateway's SA can only change those keys ([vap]).

### maxAgents cap
There is no multi-object transaction, so per-pod CAS cannot enforce a cross-pod count. Evidence supports two options:

- **A, recommended: create-side structural bound** (Agones `maxReplicas`, [ag-fas-code]).
    - The operator, as single writer with expectations or an RV gate (§2), keeps `count(pods of agent not in {terminated, Failed}) ≤ maxAgents`, counting pending, warm, active, cooldown and draining. A claim only flips existing pods, so `active ≤ maxAgents` holds by construction. The warm target is `min(buffer, maxAgents − nonWarmLive)`.
    - Trade-offs: draining old-revision pods occupy cap slots, so a rollout at the cap waits for calls to end. That is semantically right, but rollouts stall. Correctness depends on one operator writer: two kopf instances with equal priority freeze, while a misconfigured split-brain overshoots, bounded by in-flight creates. A per-agent-namespace `ResourceQuota` `pods` hard limit can serve as an apiserver-enforced backstop (403 on exceed; quota scopes can't select labels) ([rq]).
- **B: one serialized allocator per agent shard.** This is a leader-elected claim service holding an assume-style in-memory count, like kube-scheduler or the Agones processor ([k-sched-one], [ag-4190]). The Gateway calls it for claims.
    - It allows a claim-time cap independent of pod count (for example, pods > cap for faster warm-up). The cost is an extra hop, failover latency (Lease) and another component.

### Cold-start demand signalling (Gateway → operator)
- **Recommended:** follow the Knative and KEDA precedent and keep demand *out* of the API.
    - The Gateway holds a per-agent pending-waiter count in memory.
    - On the first waiter it pushes a "poke" (HTTP POST to the operator, like Knative's immediate first-request stat, [kn-cr-first]).
    - The operator also *polls* every Gateway pod's `/demand` every ~1 s (KEDA `queuePinger`, [keda-pinger]). The poll heals lost pokes, and a crashed Gateway's demand disappears with its requests.
    - The operator creates `min(demand − warm − pending, cap headroom)` pods.
- Trade-offs:
    - The operator must discover Gateway replicas (an EndpointSlice watch) and is a single point while it is down. Demand is invisible to `kubectl`.
    - The alternative is a claim object (`SessionRequest` CR, as with SandboxClaim or GameServerAllocation): durable and auditable, but one create and one delete per cold start, plus GC.
    - Avoid a demand *counter* on a shared object: it is a hot-spot for CAS conflicts.

### Pod-ready wakeup (operator → Gateway)
- No push is needed. The Gateway's own pod watch sees `state=warm`/Ready transitions. Implement the KEDA `ReadyEndpointsCache` pattern: an atomic per-agent snapshot plus a broadcast `asyncio.Event` that is replaced on each transition, with re-check-after-subscribe ([keda-rec]).
- Bound each wait with `asyncio.timeout(readiness_timeout)` and cap the waiters per agent. On overflow or timeout, return 503 (Knative, [kn-handler]) or 504 (KEDA, [keda-resolver]).
- Trade-offs:
    - Watch latency is added to every cold start (Knative adds active probing for this reason, [kn-rb-probe]).
    - A thundering herd: N waiters race for one new warm pod, and the losers get 422 and wait again. Wake waiters FIFO per agent and let at most `#warm` of them attempt claims.

### Session→pod lookup
- Use the Gateway cache index `session → pod` built from the session label (§6). On a miss, check the replica's own just-written claim response first, then fall back to a server-side `labelSelector` LIST.
- Trade-offs: label values are ≤63 chars ([labels]), so use a UUID. Another replica's cache lags by watch latency, and the fallback LIST costs an API read.

### Release and reuse (Cooldown)
- At call end, the Gateway (or the pod) sends `test state==active` + `test session==<sid>` → `state=cooldown`, removing the session label. The session test prevents ABA: a late release cannot free a pod that has since been reclaimed.
- The pod resets itself (Agones `SDK.Ready()` reuse model, [ag-reuse]). The operator flips `cooldown→warm` (`test cooldown`) when it sees the pod Ready again and the revision is still current. Otherwise it flips `cooldown→terminated` and deletes.
- Trade-offs: reuse saves boot time but risks leaking state between calls (Agones: terminating after one session is "better for … safety", [ag-reuse]). Consider a `reuse-count` annotation with a max. If the pod itself writes labels, it needs patch RBAC on pods, so prefer operator-driven flips.

### Drain on revision change
- Warm or cooldown pods of the old revision: CAS to `draining`, then delete them (uid precondition).
- Active pods: never delete. Add a `drain-requested` annotation (Agones `allocationOverflow`, [ag-fleet-upd]). Release then routes to `terminated` instead of `cooldown`.
- Protect active pods from voluntary disruption, in three ways:
    - Set `safe-to-evict: "false"` only while active (agent-sandbox strips "true" on adoption, [as-complete]).
    - Use a PDB with `maxUnavailable: 0` selecting `state=active` (Agones safe-to-evict PDB, [ag-pdb]).
    - Set `terminationGracePeriodSeconds` ≥ the maximum call length, with a `preStop` that waits for the call to finish ([pod-term]).
- Trade-offs: a PDB only stops evictions ([disruptions]), and managed node upgrades may override it after about 1 h ([ag-disrupt]). CA caps graceful termination at 10 min ([ca-faq-grace]). Rollouts take as long as the longest call.

### Crash and orphan garbage collection
- **Pod crash.** Use `restartPolicy: Never`, so the pod goes `Failed`. The operator CAS-flips it to `terminated` and deletes it. The session mapping *is* the pod label, so it vanishes with the pod: no ghosts.
- **Gateway crash after the claim, before media connects.** The pod is `active` with no peer. The pod knows whether it has a live connection, so let it report idle (a readiness or custom condition). Alternatively, an operator timer reclaims pods that have been `active` with `claimed-at` older than T and no connection signal, using `test session==<sid>`.
- **Stuck `pending`.** A timer deletes pods past their boot deadline.
- **Revision CR deletion.** Set `ownerReferences` on pods so cascading deletion removes them ([gc]).
- **Orphan cache entries after a 410 gap.** Use the deleted-set diff on re-list (§8.2); don't rely on kopf indexes for this (§8.1).
- Trade-offs: timer-based reclaim needs conservative T values (a false reclaim drops a live call). Pod-reported idleness is more precise but adds a pod-side status writer, which must also be CAS (`test state==active`).

---

## References
[ag-cache]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocation_cache.go#L60-L120
[ag-listen]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocator.go#L496-L606
[ag-const]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocator.go#L84-L93
[ag-main]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/cmd/allocator/main.go#L97-L140
[ag-gsa-doc]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Reference/gameserverallocation.md#allocation-batching
[ag-apply]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocator.go#L655-L710
[ag-workers]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocator.go#L607-L646
[ag-local]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/allocator.go#L264-L312
[ag-4190]: https://github.com/agones-dev/agones/issues/4190
[ag-features]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/util/runtime/features.go#L78-L90
[ag-proc-main]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/cmd/processor/main.go
[ag-proc-tpl]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/install/helm/agones/templates/processor.yaml#L113-L116
[ag-proc-doc]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserverallocations/processor/doc.go
[ag-values]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/install/helm/agones/values.yaml#L290-L315
[ag-load]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/test/load/allocation/README.md
[ag-helm]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Installation/Install%20Agones/helm.md
[ag-gss-compute]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserversets/controller.go#L393-L470
[ag-gss-delete]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserversets/controller.go#L572-L588
[ag-gss-statecache]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/gameserversets/gameserver_state_cache.go
[ag-fleet-upd]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Guides/fleet-updates.md
[ag-fleet-ref]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Reference/fleet.md
[ag-sdk]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Guides/Client%20SDKs/_index.md#lifecycle-management
[ag-reuse]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Integration%20Patterns/reusing-gameservers.md
[ag-gs-patch]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/apis/agones/v1/gameserver.go#L927-L957
[ag-sdkserver]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/sdkserver/sdkserver.go#L452
[ag-fas-code]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/pkg/fleetautoscalers/fleetautoscalers.go#L316-L353
[ag-fas-ref]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Reference/fleetautoscaler.md
[ag-cl-guide]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Guides/counters-and-lists.md#allocation
[ag-disrupt]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/site/content/en/docs/Advanced/controlling-disruption.md
[ag-pdb]: https://github.com/googleforgames/agones/blob/854d81dc982e1ae723cdacfac24acc050117fcc6/install/helm/agones/templates/pdb.yaml
[k-exp-doc]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/controller_utils.go#L127-L140
[k-exp-timeout]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/controller_utils.go#L72
[k-exp-sat]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/controller_utils.go#L192-L225
[k-exp-uid]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/controller_utils.go#L343-L420
[k-rs-manage]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/replicaset/replica_set.go#L685-L790
[k-rs-sync]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/replicaset/replica_set.go#L838-L880
[k-rs-handlers]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/replicaset/replica_set.go#L491-L645
[k-rs-cs]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/replicaset/replica_set.go#L175-L198
[k-rs-ensure]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/controller/replicaset/replica_set.go#L812-L837
[cg-consistency]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/client-go/util/consistency/consistency.go
[k-features]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/features/kube_features.go
[kep5647]: https://github.com/kubernetes/enhancements/blob/a94b303091b16e19b4cbc796a62b40e0e24d9045/keps/sig-api-machinery/5647-stale-controller-handling/README.md
[kep5647-yaml]: https://github.com/kubernetes/enhancements/blob/a94b303091b16e19b4cbc796a62b40e0e24d9045/keps/sig-api-machinery/5647-stale-controller-handling/kep.yaml
[kep5504]: https://github.com/kubernetes/enhancements/blob/a94b303091b16e19b4cbc796a62b40e0e24d9045/keps/sig-api-machinery/5504-comparable-resource-version/README.md
[kep5504-yaml]: https://github.com/kubernetes/enhancements/blob/a94b303091b16e19b4cbc796a62b40e0e24d9045/keps/sig-api-machinery/5504-comparable-resource-version/kep.yaml
[conv-cc]: https://github.com/kubernetes/community/blob/f9a2228599b006184b1ae879c5a11f8ce73c1e7e/contributors/devel/sig-architecture/api-conventions.md#concurrency-control-and-consistency
[concepts-rv]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/api-concepts.md#L1517-L1530
[concepts-bm]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/api-concepts.md#L467-L496
[concepts-patch]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/api-concepts.md#L1379-L1420
[concepts-jsonpatch]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/api-concepts.md#L1470-L1496
[concepts-ssa]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/api-concepts.md#L1498-L1515
[ssa]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/using-api/server-side-apply.md#L148-L390
[k-store]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/apiserver/pkg/registry/generic/registry/store.go#L860-L882
[cr-patch]: https://github.com/kubernetes-sigs/controller-runtime/blob/1e19b8e06116d06d05dc518c6632817cef14e083/pkg/client/patch.go#L59-L73
[k-patch]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/apiserver/pkg/endpoints/handlers/patch.go#L400-L428
[k-patch-apply]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/apiserver/pkg/endpoints/handlers/patch.go#L624-L660
[k-meta-precond]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/apimachinery/pkg/apis/meta/v1/types.go
[k-binding]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/registry/core/pod/storage/storage.go#L224-L335
[k-storeerr]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/apiserver/pkg/storage/errors/storage.go#L100-L112
[cg-retry]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/client-go/util/retry/util.go
[as-retry]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxclaim_controller.go#L1678-L1726
[k-sched-one]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/scheduler/schedule_one.go#L130-L285
[k-sched-cache-if]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/scheduler/backend/cache/interface.go#L30-L80
[k-defaultbinder]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/pkg/scheduler/framework/plugins/defaultbinder/default_binder.go
[as-adopt]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxclaim_controller.go#L1433-L1530
[as-adoptable]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxclaim_controller.go#L3112-L3155
[as-complete]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxclaim_controller.go#L1534-L1632
[as-resolve]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxclaim_controller.go#L1727-L1797
[as-le-flag]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/cmd/agent-sandbox-controller/main.go#L101
[as-le]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/cmd/agent-sandbox-controller/manageroptions.go
[as-wp-exp]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/extensions/controllers/sandboxwarmpool_controller.go
[as-perf]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/docs/performance-tuning.md
[as-apf]: https://github.com/kubernetes-sigs/agent-sandbox/blob/bc731ac9751bcf5cf204ffa611cdc14916f85330/docs/apf-insulation.md
[kn-rb-inf]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/net/revision_backends.go#L476-L510
[kn-rb-probe]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/net/revision_backends.go#L90-L145
[kn-thr-ib]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/net/throttler.go#L695-L780
[kn-thr-const]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/net/throttler.go#L50-L62
[kn-handler]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/handler/handler.go#L112-L148
[kn-main-timeout]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/cmd/activator/main.go#L232-L247
[kn-main-ws]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/cmd/activator/main.go#L217-L223
[kn-cr-first]: https://github.com/knative/serving/blob/765a8351b65ddda37dd8f5e248af65bbf236ba47/pkg/activator/handler/concurrency_reporter.go#L108-L154
[ep-dep]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/blog/_posts/2025/endpoints-deprecation.md
[keda-rec]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/pkg/k8s/ready_endpoints_cache.go#L20-L180
[keda-rec-inf]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/pkg/k8s/ready_endpoints_cache.go#L328-L360
[keda-timeouts]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/interceptor/config/timeouts.go#L15-L30
[keda-resolver]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/interceptor/middleware/endpoint_resolver.go#L48-L100
[keda-serving]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/interceptor/config/serving.go#L56-L66
[keda-pinger]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/scaler/queue_pinger.go#L54-L80
[keda-handlers]: https://github.com/kedacore/http-add-on/blob/b734300d2494e508511812a424a07bef3eef7eb4/scaler/handlers.go#L67-L110
[cg-index]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/client-go/tools/cache/index.go#L35-L100
[cr-iface]: https://github.com/kubernetes-sigs/controller-runtime/blob/1e19b8e06116d06d05dc518c6632817cef14e083/pkg/client/interfaces.go#L200-L204
[kopf-idx]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/indexing.rst
[labels]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/overview/working-with-objects/labels.md#L60-L80
[disruptions]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/workloads/pods/disruptions.md
[ca-faq]: https://github.com/kubernetes/autoscaler/blob/2e584ee816165da871fe5e8f45bfb1bc1d17edcb/cluster-autoscaler/FAQ.md#what-types-of-pods-can-prevent-ca-from-removing-a-node
[ca-faq-grace]: https://github.com/kubernetes/autoscaler/blob/2e584ee816165da871fe5e8f45bfb1bc1d17edcb/cluster-autoscaler/FAQ.md#does-ca-respect-gracefultermination-in-scale-down
[ca-faq-flag]: https://github.com/kubernetes/autoscaler/blob/2e584ee816165da871fe5e8f45bfb1bc1d17edcb/cluster-autoscaler/FAQ.md#what-are-the-parameters-to-ca
[pod-term]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/workloads/pods/pod-termination.md
[kopf-watch]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/kopf/_cogs/clients/watching.py#L155-L240
[kopf-watch-params]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/kopf/_cogs/clients/watching.py#L260-L290
[kopf-cfg]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/kopf/_cogs/configs/configuration.py#L270-L340
[kopf-peer]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/peering.rst
[ka-le]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/leaderelection/resourcelock/leaselock.py
[kopf-cont]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/continuity.rst
[kopf-crit]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/critiques.rst
[kopf-timers]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/timers.rst
[kopf-daemons]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/daemons.rst
[kopf-recon]: https://github.com/nolar/kopf/blob/98b067dd737f7fbc2d7bd57e9716041d78f806b2/docs/reconciliation.rst
[ka-watch-unmarshal]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/watch/watch.py#L74-L140
[ka-watch-next]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/watch/watch.py#L153-L215
[ka-cfg]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/client/configuration.py#L207
[ka-rest]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/client/rest.py#L50-L72
[ka-ct]: https://github.com/tomplus/kubernetes_asyncio/blob/bddc9afa443dbb85b1d6bc772046ad8fc3a6693f/kubernetes_asyncio/client/api_client.py#L528-L552
[cg-config]: https://github.com/kubernetes/kubernetes/blob/ce9710e510979a14cdbe27f70fd695cf5a703db7/staging/src/k8s.io/client-go/rest/config.go#L48-L49
[py-informer]: https://github.com/kubernetes-client/python/blob/2ea2c0a4fcf8206d71bd46b21806a32fb769e15a/kubernetes/informer/informer.py#L281-L479
[apf]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/cluster-administration/flow-control.md
[slos]: https://github.com/kubernetes/community/blob/f9a2228599b006184b1ae879c5a11f8ce73c1e7e/sig-scalability/slos/slos.md
[vap]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/reference/access-authn-authz/validating-admission-policy.md
[rq]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/policy/resource-quotas.md
[gc]: https://github.com/kubernetes/website/blob/d66f2f5c53be14147256ba948daef78d0d66f9c6/content/en/docs/concepts/architecture/garbage-collection.md#L58-L70
