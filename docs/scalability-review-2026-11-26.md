# Voiceplane Scalability Review — 2026-11-26

Scope: the gateway (`packages/gateway`), operator (`packages/operator`), runner callbacks (`packages/runner`), shared Redis/Lua state (`packages/common`), dashboard (`dashboard/src`), CLI, and the Helm chart (`charts/voiceplane`). Branch `helm-official-dependencies-and-sip` @ `d374d6c`.

The review asks what breaks when there are **thousands of agents**, **many gateway/operator replicas**, **large clusters (1000s of nodes)**, **millions of sessions**, **millions of users**, and **billions of audit rows**. It pays particular attention to **cross-boundary effects**, where load in one component degrades another.

Each finding is tagged:

- **[verified]**: the mechanism was read in code or in the installed library source at the cited line.
- **[inferred]**: the mechanism is verified, but the numeric threshold is an estimate. Nothing was load-tested.

---

## 1. Executive summary

The design (Redis warm-pool claiming, pod-per-session isolation, an FSM-driven operator) is sound for tens of agents and hundreds of concurrent calls. Five structural problems set the ceiling well below the target scale.

1. **The operator turns call traffic into O(pods²) kube-apiserver load, and it watches every pod in the cluster.**
   - Every call start and end patches a pod label, and the default `reusePolicy: Never` deletes and recreates the pod.
   - Each resulting pod event triggers a full reconcile: a VoiceAgent GET plus a LIST of all of that agent's pods.
   - Reconciles run on one leader, serialized per agent, with no coalescing.
   - The kopf pod watch has no server-side label selector, so the operator streams every pod event in the cluster, not only Voiceplane pods.
2. **The dashboard polls the apiserver and Postgres directly, and nothing in between caches.**
   - Every open tab sends 5 requests every 4 s. These include full pod and agent LISTs and two `COUNT(*)` over `sessions`.
   - In the "All Organizations" view this fans out to one LIST per tenant namespace, all at once.
   - These calls share the gateway's single event loop and its 100-connection Kubernetes client pool with live call setup and WebSocket audio proxying.
3. **Redis is a single point of failure with no headroom, in three ways.**
   - The single Valkey pod is capped at 256 MiB with no `maxmemory`.
   - The Lua scripts touch keys they do not declare, so Redis Cluster is not possible.
   - Each gateway replica has a non-blocking 100-connection pool, while every cold-start waiter holds a dedicated pub/sub connection for up to 60 s. A burst of about 100 cold starts on one replica makes every Redis call on that replica fail, readiness included.
4. **Postgres hot paths do whole-table or whole-month work.**
   - Every `/start` runs a monthly usage aggregate when a quota exists.
   - Every webhook event scans all webhooks.
   - Each timeline batch (up to every 2 s per active call) re-reads all of that session's stored events.
   - Retention runs as single-transaction DELETEs over millions of rows.
   - Each replica uses SQLAlchemy's default pool (5 steady, up to 15 at burst) against the bundled Postgres's `max_connections` of 100. That runs out at about 7 gateway replicas under concurrent load, or about 20 at the steady 5 per replica.
5. **Startup and readiness are coupled to data size and shared dependencies.**
   - Migrations and a serial RoleBinding repair over every tenant namespace run inside the lifespan, under a 60 s startup probe.
   - `/readyz` pings Redis and Postgres, so a 1 s blip on either removes every gateway replica from service at the same moment.

---

## 2. Findings by dimension

| Dimension | Breaks first at (approx.) | Findings |
|---|---|---|
| Thousands of agents | ~1–5k agents | O1 (15 s timer LIST per agent), O4 (resume herd), D1, D3, H8 (quota count/voiceagents 50) |
| Many agent pods / pod churn | ~100s of pods per agent, or ~10s of calls/s | O1, O3, O5, K1 (pod-per-call churn), K2 (imagePull Always), H8 (pods quota 100), H9 |
| Large clusters (1000s of nodes) | ~1k nodes / ~50k pods | O2 (cluster-wide pod watch), H5 (`hostNetworkCidrs` /32s in every policy), H7 (PDB maxUnavailable 0 vs drains) |
| Many gateway replicas | ~7–20 replicas (Postgres); 20–50 (rollouts) | P1 (connection pool vs `max_connections`), G5 (startup work), G6 (readiness fan-in), H1 (rollout grace), H2 (PDB/HPA/spread), W1 (idle polling) |
| Many operator replicas | any count | O4, O6: active/passive only, so standbys add watch load and no throughput |
| Millions of sessions | ~10M rows; ~1k concurrent calls | P2, P3, P4, P5, P6, G3 (Redis pool), G7 (reaper), R1 (Redis memory), D2 |
| Millions of users | ~10k users (SCIM), ~100k (admin UI) | U1, M2 (unpaged `/v1/api-keys`), D1 (a `get_user_by_id` query on every dashboard request, `auth_service.py:313`) |
| Billions of audit rows | ~100M rows | A1, P6 |
| Cross-boundary | see §3 | O1↔G1, D1→G1/G2, G3→G6, P1→G6, R1→G6, K1→O1 |

---

## 3. Cross-boundary amplification: one call, priced

Default case: warm claim, `reusePolicy: Never`, an org quota configured, one webhook subscribed.

| Phase | Gateway → kube-apiserver | Gateway → Postgres | Gateway → Redis | Operator (leader) work triggered |
|---|---|---|---|---|
| `POST /start` | GET VoiceAgent, PATCH pod (`active`) | ~8–10: API-key lookup, org→ns, `is_registered_namespace`, `get_org_quota`, 3× `compute_org_usage`, insert session, `list_matching_webhooks` (all webhooks) + enqueue | rate-limit EVAL, GET rev, claim EVAL, 2× SET token | PATCH → pod event → reconcile: GET CRD + **LIST all agent pods** + ~5 GET/SET + **1 EVAL per warm pod** (`pods_to_sync_warm_redis`) |
| During call, per batch (≤ every 2 s) | — | 5: `get_session`, `COUNT(events)`, `MAX(seq)`, **SELECT all stored events of the session**, INSERT | SET nonce (150 s TTL) | — |
| Call end | PATCH pod (`terminated`) | `get_session`, `complete_session` (several), webhook scan + enqueue | release EVAL, 2–3 GET, DEL | reconcile → DELETE pod → CREATE replacement → ~6–8 more pod events (terminating, deleted, scheduled, initialized, IP, ready, warm label), **each a full reconcile with LIST** |
| Recording (opt-in) | — | insert + metadata update | nonce | up to **25 MiB buffered in gateway RAM** |

**What this means at scale [inferred].**

- One call lifecycle causes about 8–10 operator reconciles. Each LISTs all P pods of the agent and issues W Redis EVALs, where W is the number of warm pods.
- At 50 calls/s on an agent with 1,000 pods, that is about 500 LISTs/s returning about 500k pod objects/s for one Python process to deserialize with `pod.to_dict()`. That process is capped at `500m` CPU (`values.yaml:138-145`). It cannot keep up.
- When it falls behind, a feedback loop starts:
  1. Reconcile backlog grows behind the per-agent lock.
  2. The warm pool is not replenished.
  3. More calls take the cold-start path.
  4. Each cold-start waiter publishes demand, which adds more reconciles (O3) and holds a Redis pub/sub connection (G3).
  5. The gateway's Redis pool runs dry.
  6. `/readyz` fails (G6), and the replica leaves the Service.
  7. Its load moves to the next replica, which goes through the same steps.
- Timeline ingestion alone, at 10,000 concurrent calls, is up to about 5,000 req/s and up to about 25,000 Postgres queries/s. The runner skips empty flushes (`timeline.py:262`), so the real rate depends on how chatty the calls are. Each event batch re-reads up to 2,000 rows (P4).

---

## 4. Findings (most severe first)

### Critical

#### O1. Operator: every pod event and every 15 s timer runs a full uncached reconcile [verified]
- **Where:**
  - `packages/operator/voiceplane_operator/main.py:716-720` registers `@kopf.timer(interval=15.0)` per VoiceAgent.
  - `main.py:745-759` (`on_pod_event`) calls `_reconcile_by_name` for every managed pod event. Each call does a CRD GET (`:641`) and a `list_namespaced_pod` LIST (`:289`).
  - `main.py:362-372` re-runs `REGISTER_WARM_POD_LUA` for every warm pod on every reconcile.
  - `redis_sync.py:175-193` issues one unpipelined `GET` per active-set member.
- **Mechanism:**
  - There is no informer or cache. The kopf pod watch already delivers pod bodies but they are discarded; the reconcile LISTs them again.
  - The per-agent `asyncio.Lock` (`main.py:62,627`) serializes reconciles but does not coalesce them. N queued events run N full reconciles back to back, each on stale input.
  - The operator itself PATCHes pod labels (`:251,354`), which generates more pod events for it to process.
- **Threshold [inferred]:**
  - The timer alone is about 67 LIST/s at 1,000 agents and about 333 LIST/s at 5,000.
  - With churn, cost is O(events × P) LIST work plus O(events × W) Redis work per agent.
- **Impact:**
  - Cluster-wide API Priority and Fairness throttling (429s), which other controllers feel too.
  - Operator CPU starvation, which delays warm-pool replenishment, which turns into user-visible cold starts and 504s.
- **Fix:**
  - Build a per-agent pod index from the watch stream (kopf `on.event` body, or a `kubernetes_asyncio` informer). Reconcile from the index.
  - Debounce or coalesce: keep a dirty-set per agent so one reconcile drains all events queued behind the lock.
  - Pipeline Redis calls, and sync warm pods only when they differ from the Redis set (one `SMEMBERS` diff).
  - Raise the timer interval (60 s+) once events drive the reconcile.

#### O2. Operator watches every pod in the whole cluster [verified]
- **Where:**
  - `deploy/docker/python.Dockerfile:88` runs `kopf run -A`.
  - `on_pod_event` filters with `labels={LABEL_MANAGED_BY: ...}` (`main.py:745`).
  - kopf 1.45 sends a `labelSelector` only from `settings.watching.label_selectors`. See `.venv/.../kopf/_cogs/clients/watching.py:263-271` and `configuration.py:296`, whose docstring says those selectors are "for server-side filtering … regardless of what other client-side filters exist on the handlers".
  - The operator never sets `settings.watching.label_selectors` (grep finds nothing). Handler `labels=` is therefore filtered client-side.
  - The operator's `ClusterRole` grants `pods: get/list/watch` through a `ClusterRoleBinding` (`charts/voiceplane/templates/rbac.yaml:110-144`), so the cluster-wide watch is allowed and does run.
  - Note: an earlier sub-review said this filter was server-side. The installed kopf source shows it is not.
- **Impact:**
  - On a cluster with 1000s of nodes and about 100k pods, each operator replica (leader and standbys) starts with a full cluster pod LIST.
  - It then deserializes every pod status update in the cluster: kubelet heartbeats on conditions, other teams' rollouts, and so on.
  - That costs memory, CPU and apiserver watch bandwidth for pods that are not Voiceplane's.
- **Fix:** in `on_startup` set `settings.watching.label_selectors['v1', 'pods'] = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"`. This uses the same key form as `kopf.on.event('v1', 'pods')`; see `kopf/_cogs/configs/arrays.py:24-35`. Consider limiting namespaces to tenant namespaces with `--namespace` patterns or a namespace label.

#### G3. Gateway Redis pool: cold-start waiters exhaust a non-blocking 100-connection pool [verified mechanism, inferred threshold]
- **Where:**
  - `packages/gateway/voiceplane_gateway/main.py:232` calls `Redis.from_url(...)` with no `max_connections` and no `BlockingConnectionPool`.
  - redis-py 8 defaults to `max_connections or 100` (`redis/asyncio/connection.py:3120`) and raises `MaxConnectionsError("Too many connections")` at the limit (`:3344`) instead of waiting.
  - `pool_manager.py:203-246`: each cold-start waiter opens its own `pubsub()`, which takes a dedicated connection, holds it for up to `coldStartTimeoutSeconds` (default 60, `crd.py:39-42`), and also polls the claim Lua every 0.5 s.
- **Threshold:** about 100 concurrent cold-start waiters on one replica, fewer while other requests are in flight. A morning traffic spike on a `minAgents: 0` agent, or warm-pool exhaustion caused by O1, gets there easily.
- **Impact:**
  - Every Redis operation on that replica fails: auth revocation checks, rate limits, claims, nonce checks and `/readyz`.
  - The replica goes NotReady, and its load cascades to the others (G6).
- **Fix:**
  - Use one shared pub/sub subscriber per replica that fans out to in-process `asyncio.Event`s keyed by `(ns, agent)`, or a keyspace or stream wait.
  - Use a `BlockingConnectionPool` with an explicit size and timeout.
  - Cap concurrent cold-start waiters per agent and per replica, and return 503 with `Retry-After` beyond the cap.

#### P1. Postgres connections: default pools × replicas versus `max_connections=100`; bundled Postgres is a single small primary [verified; sizing from sub-review]
- **Where:**
  - `db.py:235-239` sets no `pool_size` or `max_overflow`, so SQLAlchemy's defaults of 5 + 10 apply (`sqlalchemy/pool/impl.py:75-76`).
  - The Dockerfile runs a single uvicorn worker (`python.Dockerfile:81`).
  - The bundled Postgres has 1 replica, 1 CPU/1 Gi, an 8 Gi PVC, and no `max_connections` override, so the default of 100 applies (`charts/voiceplane/charts/postgresql/values.yaml`, `statefulset.yaml:16`).
- **Threshold:** at burst, 7 gateway replicas × 15 = 105 > 100. At the steady 5 per replica, about 20 replicas. Each migration or admin connection pushes it further.
- **Impact:**
  - "too many clients" errors cause `/readyz` failures and a cascade.
  - Pool checkout waits default to 30 s, so request latency balloons before anything errors out.
- **Fix:**
  - Expose pool size and overflow as values.
  - Put PgBouncer in transaction mode in front of Postgres.
  - For production, require an external or HA Postgres (CloudNativePG or managed) with backups and read replicas. Move dashboard and analytics reads to a replica.

#### D1. Dashboard polls every 4 s on every page with no server-side cache; "All Organizations" fans out per namespace [verified]
- **Where:**
  - `dashboard/src/app/useClusterData.ts:12` sets `POLL_INTERVAL_MS = 4000`.
  - `:61-67` issues `getOverview`, `listAgents`, `listPods`, `listSessions` and `listSecrets` in parallel. It is mounted app-wide, so it runs on the Users and Audit pages too.
  - `routes/private.py:98-106` (`/v1/overview`) LISTs agents and pods again only to count them and runs two `COUNT(*)` (`db.py:532-544`).
  - `k8s_client.py:794-806` (`_list_in_namespaces`) uses `asyncio.gather` with one LIST per tenant namespace and no concurrency bound. `list_agents('*')` (`:171`) uses no `limit` or `continue`.
- **Threshold [inferred]:**
  - About 1.25 req/s per visible tab, about 5 apiserver LISTs per cycle, plus about 5 user lookups (`auth_service.py:313`).
  - An admin "*" tab with 1,000 orgs sends about 3,000 LISTs per cycle.
- **Cross-boundary impact:**
  - kubernetes_asyncio's aiohttp pool defaults to 100 connections (`kubernetes_asyncio/client/configuration.py:207`). A "*" fan-out queues the call-setup `GET VoiceAgent` / `PATCH pod` (`/start` hot path) behind it.
  - `pod.to_dict()` over thousands of pods (`k8s_client.py:407`) is CPU-bound on the same single event loop that proxies WebSocket audio frames (`transports/websocket.py:400-440`). The likely result is audio jitter and higher time-to-first-audio while dashboards are open.
- **Fix:**
  - Back the gateway with informer caches (watch pods and VoiceAgents once per replica, or once in a dedicated read service), or a 2–5 s TTL cache per namespace.
  - Have `/overview` use counts from the operator-maintained CRD status (`status.counts` already exists) instead of LISTs.
  - Poll per page, use SSE deltas, back off when idle, and slow the "*" view to 30 s.
  - Replace `COUNT(*)` with maintained counters (see P2).

#### G6. `/readyz` checks Redis and Postgres on every replica, so a dependency blip takes all of them out together [verified]
- **Where:** `charts/voiceplane/templates/gateway.yaml:125-130` points readiness at `/readyz` with the default 1 s timeout. `main.py:388-412` pings Redis and the DB there.
- **Impact:**
  - A Valkey restart (R1), a Postgres failover, a connection-pool exhaustion (P1) or a Redis pool exhaustion (G3) marks all 20–50 replicas NotReady at once.
  - The Service then has zero endpoints, so every new call fails. Whether established WebSockets survive depends on the load balancer or ingress; many keep them open, some reset them.
- **Fix:** readiness should report local health only (event loop responsive, not draining). Expose dependency health as metrics and alerts. If dependencies must gate readiness, use a long timeout and a high `failureThreshold`, and keep serving on a degraded path.

#### R1. Valkey: standalone, 256 MiB limit, no `maxmemory`, shared by every component; Lua makes Redis Cluster impossible [verified]
- **Where:**
  - `charts/voiceplane/values.yaml:471-507` (valkey `limits.memory: 256Mi`, `cpu: 250m`, `appendonly yes`, standalone with `Recreate`). No `maxmemory` anywhere.
  - `packages/common/voiceplane_common/state.py:93-101` (`CLAIM_WARM_POD_LUA`) and `:145` (`RELEASE_POD_LUA`) build key names inside Lua (`'voiceplane:pod:'..ns..':'..pod_name` and so on) that are not passed in `KEYS`. Keys carry no hash tags.
- **Threshold [inferred]:**
  - 10k concurrent calls is about 5k internal callbacks/s. With the 150 s nonce TTL (`routes/internal.py:46`), that is about 750k live nonce keys, roughly 75–100 MB.
  - On top of that come about 5 keys per session, JWT revocations, LiveKit state, and the AOF-rewrite fork's copy-on-write overhead. That adds up to an OOMKill at 256 MiB, then an outage through G6.
- **Impact:**
  - The only way to scale Redis is vertically.
  - Redis Cluster would reject the scripts: undeclared keys can live in other slots.
- **Fix:**
  - Use Sentinel/replication (or managed Redis) with `maxmemory` at about 75% of the limit and `maxmemory-policy noeviction`. Never use `allkeys-*`: evicting a claim or owner key would corrupt maxAgents accounting.
  - Size it at several GiB and 1–2 CPU.
  - Pass every key through `KEYS[]` with a hash tag per `{ns:agent}` so it is Cluster-ready. `voiceplane:session:{id}` is looked up by session ID alone, so it cannot share that tag. It needs a redesign, for example a session→agent index written outside the claim script, or a session ID that embeds the agent's slot.
  - Give LiveKit its own Redis.

### High

#### O3. Operator demand listener processes cold-start wakeups serially [verified]
- **Where:** `main.py:594-601`. The `async for message in pubsub.listen()` loop does `await _reconcile_by_name(...)` inline.
- **Mechanism:**
  - Every cold-start waiter publishes on `voiceplane:demand` (`pool_manager.py:213`).
  - One slow reconcile (an agent with many pods, an apiserver throttle, sequential pod creates) blocks cold-start handling for every other agent and tenant.
  - Messages are not deduplicated, so 500 waiters for one agent mean 500 sequential reconciles.
- **Fix:** dispatch each message to a per-agent "dirty" flag consumed by a bounded worker pool, and drop duplicates while one is pending.

#### O5. Pod creation is sequential inside the agent lock, with no per-pass cap [verified]
- **Where:** `main.py:456-506`, a `for _ in range(count): await create_namespaced_pod(...)` loop.
- **Threshold [inferred]:** a burst of demand for 500 pods at 20–50 ms per create holds the lock for 10–25 s. Every pod event for that agent queues behind it (O1).
- **Fix:** create pods concurrently with a semaphore (for example 20), cap creates per pass (slow-start like a ReplicaSet), and release the lock between batches.

#### K1. Pod-per-session churn: default `reusePolicy: Never` makes every call a pod delete plus create [verified mechanism, inferred throughput]
- **Where:**
  - `common/voiceplane_common/crd.py:35-36` (default `NEVER`).
  - `pool_manager.py:338-343` patches the pod to `terminated`, and the operator deletes it and creates a replacement.
- **Threshold:** 1M sessions/day is about 12 pod creates/s on average and roughly 100+/s at peak. Each one costs:
  - a scheduler decision,
  - a CNI IP allocation and release,
  - kubelet sandbox startup,
  - an image manifest check (K2),
  - ResourceQuota admission (serialized per namespace),
  - about 6–8 status writes to etcd,
  - and the operator reconciles from O1.
- **Impact:** the scheduler, kubelets and etcd write rate become the ceiling on call rate. Python model pre-warm time (Silero/turn models) also caps how fast the pool refills.
- **Fix:**
  - Make `Cooldown` reuse with a process-level reset the recommended default for trusted single-tenant agents.
  - Batch replacements.
  - Document the churn budget and alert on pod-create latency.

#### K2. `imagePullPolicy: Always` forced on every agent pod [verified]
- **Where:**
  - `operator/voiceplane_operator/pod_builder.py:218-222`.
  - `values.yaml` `forceImagePullAlways: true`.
- **Impact:**
  - Each pod create (K1) makes a registry manifest request, about 100/s at peak.
  - Pod start latency, and therefore warm-pool refill, depends on registry latency and availability. During a registry outage no warm pods can be created at all.
  - Depending on the registry, the manifest checks may also count against rate limits.
- **Fix:**
  - Preferred: put a pull-through cache or mirror inside the cluster or region (the chart already has `mirrorRegistry`). This keeps `Always` and its per-pod credential re-check, while making the manifest checks cheap and local.
  - Trade-off option: pin images by digest and use `IfNotPresent`. This removes the registry from the hot path, but a cached image then runs without a credential re-check, which gives up the pull-credential control described in the comment at `pod_builder.py:218`. Accept that only for trusted single-tenant clusters.

#### P2. `/start` hot path runs whole-month usage aggregates; the quota check is also racy [verified]
- **Where:**
  - `routes/public.py:331-336,453` call `_enforce_org_session_quotas` on every start.
  - `db.py:1619-1676` (`compute_org_usage`) runs three queries:
    - `COUNT` of active sessions,
    - `COUNT` + `SUM(duration_ms)` over every session the org started this month,
    - and a SELECT of every live session's `started_at`.
- **Threshold [inferred]:** an org with 10M sessions/month means an index range scan of up to 10M rows per call start, near month end. At 100 starts/s that saturates Postgres.
- **Concurrency bug:** the check reads and then the code inserts, across replicas. A burst of concurrent starts all pass `maxConcurrentSessions`.
- **Fix:**
  - Keep counters in Redis: `INCR`/`DECR` an active-session count per org inside the claim Lua (atomic), plus a per-org monthly-seconds counter updated on completion.
  - Reconcile the counters from Postgres asynchronously.

#### P3. Every webhook event scans all webhooks of all orgs [verified]
- **Where:** `db.py:1104-1117` (`list_matching_webhooks`). It SELECTs every active webhook, JSON-decodes `events_json` in Python, and filters by namespace in Python. It is called from `emit_event` (`webhooks.py:287`) at least twice per call (started and ended), plus on quota, claim and other events.
- **Threshold:** 10k orgs × a few webhooks × 200 events/s is millions of rows decoded per second.
- **Fix:**
  - Filter on `namespace IN (ns, '*')` in SQL, with an index on `(namespace, is_active)`.
  - Normalize event subscriptions into a join table, or cache them per replica with pub/sub invalidation.

#### P4. Timeline ingestion is O(n²) per session and runs 5 queries per batch, up to every 2 s per active call [verified]
- **Where:**
  - The runner flushes every 2 s or every 40 events (`runner/voiceplane_runner/timeline.py:132-133`).
  - `routes/internal.py:79` runs `get_session` on every callback, and `:108` sets a Redis nonce.
  - `db.py:1830-1899` (`_insert_session_events`) runs `COUNT(*)`, then `MAX(seq)`, then SELECTs all already-stored `(timestamp, type, offset)` rows of the session for dedup, then the INSERT.
  - `_key_lock` (`db.py:1393`) is per process only.
  - The runner skips empty flushes (`timeline.py:262`), so quiet calls send fewer batches.
- **Threshold [inferred]:**
  - A 2,000-event session in 40-event batches re-reads about 50k rows over its lifetime.
  - At 10k concurrent calls this is up to about 25k QPS on a single Postgres.
  - The table reaches billions of rows: up to 2,000 per session, kept 30 days.
- **Fix:**
  - A `UNIQUE(session_id, seq)` index already exists (`uq_session_events_session_seq`, `db.py:2578`). Build on it: have the runner always assign a monotonic `seq` and insert with `INSERT … ON CONFLICT DO NOTHING`. One statement, no COUNT, MAX or dedup read. Enforce the per-session cap with a cheap bound, such as rejecting `seq` above the cap.
  - Cache session auth for the call's lifetime (the callback token already binds session and pod).
  - Batch inserts through a queue or COPY.
  - Partition `session_events` by day so retention can drop partitions.

#### P5. `COUNT(*)` and analytics aggregates over the entire sessions table, refetched every ~4 s per Overview tab [verified]
- **Where:**
  - `db.py:532-544` (`count_sessions`) runs on every `/overview`.
  - `db.py:1310-1384` (`compute_session_analytics`) aggregates COUNT, SUM(CASE) and AVG over every session in scope (all of them for `*`). It then pulls 5,000 `metadata_json` rows and parses and sorts them in Python.
  - The Overview page refetches analytics whenever `totalSessions` or `activeSessions` change (`dashboard/src/pages/Overview.tsx:89-108`), which is every poll under traffic.
- **Threshold [inferred]:** at 90 M rows (1M sessions/day × 90-day retention) each count takes seconds, multiplied by every open tab.
- **Fix:**
  - Use precomputed rollups (per org per hour), maintained counters, or `pg_class.reltuples` estimates for "total".
  - Store runner metrics in typed columns instead of JSON.
  - Cache for 30–60 s, and refetch on a timer rather than on count changes.

#### P6. Retention sweeps use unbatched single-transaction DELETEs; the lock TTL is independent of runtime [verified]
- **Where:**
  - `main.py:58-95,98-112`: the sweep runs hourly under the `SET NX EX 3540` lock.
  - The purges are single statements:
    - `db.py:1901-1910` (`purge_session_events`, `DELETE … WHERE session_id IN (SELECT all sessions older than cutoff)`, re-evaluated every hour over the 30–90-day window),
    - `:1968-1985` (recordings),
    - `:2017-2032` (sessions),
    - `:2034-2041` (audit).
- **Impact:**
  - The first sweep after enabling retention, or after an outage, deletes millions or billions of rows in one transaction. That means WAL spikes, replica lag, autovacuum debt and long lock holds.
  - A sweep that runs longer than 59 minutes lets another replica start a concurrent one.
  - Recording rows are deleted and committed before their objects. Objects are then deleted serially one by one (`main.py:72-78`), and a crash mid-loop orphans S3 objects permanently. All URIs are also loaded into memory first.
- **Fix:**
  - Partition `audit_logs`, `session_events`, `sessions` and `webhook_deliveries` by time and `DROP` partitions.
  - Until then, delete in batches of about 10k by primary key with commits in between.
  - Renew the lock while working.
  - Delete objects first with S3 `DeleteObjects` (1,000 per call), or set an S3 lifecycle rule, then delete the rows.

#### G5. Gateway startup work grows with data and tenant count, under a 60 s startup probe [verified]
- **Where:**
  - The lifespan runs Alembic migrations under an advisory lock (`db.py:259-268`, `migrations_runner.py:27-32`).
  - It then runs `refresh_tenant_role_bindings` (`main.py:299`, `k8s_client.py:1030-1051`), a serial loop over every tenant namespace with about 2–4 RBAC calls each, before `yield`.
  - `gateway.yaml:119-124` gives the startup probe a 60 s budget.
- **Impact [inferred; per-namespace call count from sub-review]:**
  - With 3k+ tenants, or any migration on a large table (for example `CREATE INDEX` without `CONCURRENTLY`), the pod is killed mid-work and the migration rolls back. Every replica crash-loops.
  - A rollout of 50 replicas repeats about 50 × 2N RBAC reads.
- **Fix:**
  - Run migrations as a Helm `pre-upgrade` Job, with expand/contract migrations and `CONCURRENTLY` indexes.
  - Run the RBAC repair as a background task under a Redis lock with bounded concurrency, or as a one-off Job.

#### G1. Gateway call setup reads the VoiceAgent from the apiserver on every request [verified]
- **Where:**
  - `routes/public.py:454` (`/start`), `:927`, `:1189`, `:1571`, `:1826`, `:2164`.
  - `deps.py:187` (every agent-scoped private route).
  - `transports/livekit.py:551`, `session_lifecycle.py:107`.
- **Impact:** apiserver GET QPS equals the call-start rate plus API traffic, and it shares the 100-connection client pool with D1's LISTs. An apiserver slowdown becomes call-setup latency.
- **Fix:** keep an informer cache of VoiceAgents per replica (the objects are small and change rarely). Fall back to a GET only on a cache miss.

#### A1. Audit log design does not hold billions of rows or tenant scoping [verified]
- **Where:**
  - `db.py:2330-2345`: `audit_logs` has single-column indexes and no namespace/org column.
  - `db.py:945-961`: `list_audit_logs` has `ORDER BY timestamp DESC LIMIT n` with optional equality filters, and no offset or cursor.
  - `routes/audit.py:81-92`: list is capped at 2,000.
  - `routes/audit.py:95-151`: export is capped at 10,000, builds the CSV or JSON in memory, and ignores the `action` and `actor` parameters the dashboard sends (`dashboard/src/api/client.ts:914-921`).
- **Impact:**
  - Compliance export of more than 10k rows is impossible, and the "filtered" export is really unfiltered.
  - A rare-action filter plus `ORDER BY timestamp` may walk a large part of the timestamp index [inferred; no EXPLAIN run].
  - Org admins cannot see their own org's audit trail, because there is no namespace column.
  - Each audited request does a synchronous insert in the request path.
- **Fix:**
  - Add `namespace` and composite indexes `(namespace, timestamp)` and `(action, timestamp)`, or BRIN on `timestamp` in a time-partitioned table.
  - Use keyset pagination (`before=(timestamp,id)`).
  - Export through `StreamingResponse` or an async job writing to object storage.
  - Optionally batch audit writes through a queue, and keep the SIEM stdout stream as the system of record at very high volume.

#### U1. Users: full-table loads and an index-defeating, truncating SCIM path [verified]
- **Where:**
  - `db.py:578-581` (`list_users`, no limit) is used by `GET /v1/admin/users` (`routes/auth.py:544-557`), which then filters in Python for org admins. The Users page renders everything client-side.
  - SCIM for a tenant-scoped token (`routes/scim.py:580-593`) loads `limit=10_000` users, then filters by namespace in Python. Email and externalId filters are pushed into SQL, so filtered lookups are fine. An unfiltered list, however, silently leaves out every in-scope user beyond the first 10,000 SCIM-managed users globally, and its `totalResults` is wrong.
  - `db.py:597-602` filters on `lower(email)` and `lower(coalesce(external_id,''))`, which cannot use the plain `email`/`external_id` indexes. Every SCIM lookup is a sequential scan.
  - Org membership is a JSON text column (`allowed_namespaces_json`), so "users in org X" cannot be indexed.
- **Fix:**
  - Emails are already lowercased on write (`db.py:560,645,679`), so compare `email` directly. Add a functional index or `citext` for `external_id`.
  - Add a `user_namespaces(user_id, namespace)` join table.
  - Use server-side search with keyset paging for the admin API and SCIM.

### Medium

#### O4. Operator restart or failover is a thundering herd; standbys add no throughput [verified]
- **Where:**
  - `@kopf.on.resume` (`main.py:709`) fires for every agent at startup, at once. No worker limit is configured.
  - `values.yaml:128-129` defaults to `replicas: 1, leaderElection: false`.
  - With leader election on, standbys still run every watch (O2) and every timer task, and only skip the handler bodies.
- **Fix:**
  - Stagger resume work through the bounded worker pool (O3).
  - Default to 2 replicas with leader election.
  - To scale out, shard by namespace hash (each replica leads a shard) instead of active/passive.

#### O6. Single-leader operator is a hard throughput ceiling [verified]
One Python process running one event loop handles all reconciles, for every tenant. Combined with O1, this is the platform's first bottleneck. Fixing O1 and O3 buys a lot. Beyond that, the fix is the sharding described in O4.

#### G2. Gateway HTTP clients are created per request [verified]
- **Where:**
  - The session HTTP proxy (`routes/public.py:1887`) and activation (`:313`).
  - LiveKit (`transports/livekit.py:199-202`), Daily (`transports/daily.py:65,106`) and `session_lifecycle.py:79,97`.
- **Impact:** no keep-alive, a TCP (and TLS, to LiveKit and Daily) handshake on every call, and ephemeral-port and conntrack pressure at high call rates.
- **Fix:** keep one long-lived `httpx.AsyncClient` per upstream on the `GatewayContext`, with explicit `Limits`.

#### G4. Recording uploads are buffered fully in gateway memory [verified]
- **Where:** `routes/internal.py:177-240` and `_read_body_limited` (up to `MAX_RECORDING_BYTES`, 25 MiB).
- **Impact [inferred]:** 500 calls ending at the same time (a campaign or shift end) is about 12 GB of transient RSS spread across replicas, which risks OOMKills that drop live WebSocket calls on the same pods.
- **Fix:** issue presigned S3/GCS PUT URLs to the runner, or stream the body to storage.

#### G7. Session reaper scans only the oldest 500 active sessions [verified]
- **Where:** `main.py:121` and `db.py:1992-2001`, `ORDER BY started_at ASC LIMIT 500`.
- **Impact:**
  - With more than 500 concurrent long calls, each pass re-examines the same 500 oldest healthy sessions. Orphans among newer sessions wait until they reach the oldest 500.
  - Meanwhile they inflate `activeSessions`, which feeds the quota check in P2 and can falsely return 429 to a tenant.
- **Fix:** page through with a cursor across passes, or drive reaping from pod-deletion events.

#### W1. Webhook worker: small batches, head-of-line blocking, no per-tenant fairness [verified]
- **Where:**
  - `webhooks.py:207-262`: batch size 10 (`config.py:133`), and `asyncio.gather` waits for the slowest endpoint.
  - The claim ordering is global by `next_retry_at` (`db.py:1241`).
- **Impact:**
  - One tenant's slow or dead endpoint, with a large backlog, slows delivery for every tenant.
  - Every replica polls the DB every second (50 replicas is 50 claim queries/s while idle).
- **Fix:**
  - Process deliveries as they complete, with a concurrency pool instead of a batch barrier.
  - Use per-webhook circuit breakers or concurrency caps.
  - Use a fair scheduler (round-robin by `webhook_id`).
  - Use `LISTEN/NOTIFY` or the existing in-process wakeup instead of 1 s polling.

#### D2. Dashboard pages filter fixed windows client-side, so results are wrong at scale [verified]
- **Sessions page:** filters status and search over the newest 100 only (`dashboard/src/pages/Sessions.tsx:197-206`). "Active sessions" hides any active call older than the newest 100.
- **Playground:** detects its own call ending by scanning `listSessions(agent, {limit: 25})` every 3 s (`Playground.tsx:494-506`). Past 25 newer sessions on that agent it never sees its own call end. It should use `GET /v1/sessions/{id}`.
- **Fix:** move filters and search to the server, and use keyset cursors.

#### D3. Dashboard rendering is O(agents × pods) and has no virtualization [verified]
- **Where:** `pages/Agents.tsx:792` runs `pods.filter(...)` inside each agent row. That is about 20M comparisons per render at 2k agents × 10k pods, and it runs on every poll and keystroke. The same pattern is in `Organizations.tsx`. Overview, the CommandPalette and Users render full lists.
- **Fix:** build a `Map` keyed by `ns/name` once in `useMemo`, use `react-window`, and run search on the server.

#### D4. Pod log "follow" re-fetches the whole tail every 3 s [verified]
- **Where:** `components/PodLogDrawer.tsx:105-121`. Each fetch does a `read_namespaced_pod` plus `read_namespaced_pod_log` through the apiserver to the kubelet. The gateway already supports `follow=true` streaming.
- **Same pattern:** `SessionTimelineDrawer.tsx:186-207` reloads the full timeline every 3 s.
- **Fix:** stream logs, and fetch the timeline incrementally with `?afterSeq=`.

#### H1. Gateway rollouts drop calls longer than about 2 minutes [verified]
- **Where:** `values.yaml:163` sets `terminationGracePeriodSeconds: 120`, and `gateway.yaml:138-141` has a `preStop` of `sleep 5`. The gateway proxies media WebSockets (`transports/websocket.py:400`), and sessions may run up to 4 h (`maxDurationSeconds` ≤ 14400).
- **Impact:** every rollout or scale-down across 50 replicas drops in-flight calls.
- **Fix:** on SIGTERM, fail readiness and drain WebSockets. Make the grace period configurable up to the longest session. Use `maxUnavailable: 0`.

#### H2. Gateway has no HPA, a fixed `minAvailable: 1` PDB and node-only soft spread [verified]
- **Where:** there is no HPA template. `templates/pdb.yaml:11` uses `minAvailable: {{ gatewayMinAvailable }}` (default 1). The spread is `ScheduleAnyway` on hostname only.
- **Impact:** a node-pool upgrade may evict 49 of 50 replicas, and there is no zone spread.
- **Fix:** `maxUnavailable: 10%`, zone topology spread, and an HPA on CPU or active-WebSocket count.

#### H5. Network policy problems at cluster scale [verified: peers included in the policies; inferred: per-node /32 counts and environment-variable size]
- **`hostNetworkCidrs` per-node /32s:**
  - They are repeated in every tenant's isolation policy and in several component policies (`_helpers.tpl:1234-1248`).
  - On 1,000 nodes that means thousands of ipBlocks per policy, multiplied by the number of tenant namespaces.
  - The same JSON goes into one environment variable (`VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON`), which is likely to approach the 128 KiB `MAX_ARG_STRLEN` limit.
- **Policy changes stop pod creation everywhere:** any change to that spec makes the operator's strict comparison (`main.py:171-215`, `:425-443`) refuse pod creation in every tenant namespace until each one redeploys. The gateway only re-applies the policy on deploy or activation.
- **Fix:**
  - Use CNI entity selectors (Cilium `remote-node`/`host`) or AdminNetworkPolicy.
  - Mount the spec from a ConfigMap file.
  - Run a background policy-sync sweep on upgrade.

#### H7. Per-tenant active-calls PDB is `maxUnavailable: 0`, and draining pods carry `safe-to-evict: false` [verified]
- **Where:** `k8s_client.py:1227-1275` and `templates/pdb.yaml:27` (the PDB covers `active` and `draining` pods). `main.py:260` adds the annotation to pods being drained only.
- **Impact [inferred]:**
  - Upgrades and drains of 1,000+ nodes stall until calls of up to 4 h finish.
  - The cluster autoscaler cannot compact nodes that are fragmented by long calls.
  - Each claim or release changes the PDB's matched set, so the disruption controller writes PDB status, which means more etcd writes per call.
- **Fix:** document maintenance windows. Consider bin-packing warm pods (pod affinity / `MostAllocated` scoring) so drained nodes empty faster.

#### H8. Default tenant quotas are below the advertised ranges [verified]
- **Where:** `values.yaml:64` (`pods: "100"`), `:79` (`count/voiceagents: "50"`), `:80` (`configmaps: "200"`). Compare the CRD's `maxAgents` maximum of 500 (from the sub-review). `_apply_core_object` replaces the ResourceQuota and LimitRange whenever tenant isolation is ensured (`k8s_client.py:1008-1020`).
- **Impact:** a single agent cannot exceed 100 pods per namespace, and its status silently shows `Degraded`. ResourceQuota admission serializes pod creation per namespace, which hurts with K1 churn.
- **Fix:** scale quotas per plan, validate `maxAgents` against the quota at deploy time, and skip the replace when the spec is unchanged.

#### H9. SIP, coturn and LiveKit are sized for a demo [verified]
- **Where:**
  - SIP `rtp_port: 10000-10100` (`values.yaml:724`), about 100 concurrent calls per bridge, with `replicaCount: 1`.
  - coturn `replicas: 1` hardcoded (`coturn.yaml:65`).
  - livekit-server `replicaCount: 1` (`values.yaml:567`) with hostPorts, so one per node.
- **Uncertain:** livekit `port_range_start/end: 50000-50100` (`values.yaml:589-590`) is a hard limit of about 100 ports only if the UDP mux (`udp_port`) is off. It was not verified which applies.
- **Fix:** widen the RTP range, make coturn a configurable DaemonSet or Deployment, and enable the LiveKit HPA on a dedicated node pool.

### Low

- **M1. Prometheus cardinality [verified]:**
  - Gateway metrics are labelled by `agent` (`metrics.py:5-32`), and `POD_CLAIM_DURATION` is a histogram over `agent × claim_type`.
  - At 5k agents that is about 150k series per replica, and about 7.5M across 50 replicas.
  - The `agent` label also lacks `namespace`, so two orgs' agents with the same name share series.
  - Fix: aggregate per tenant, or drop `agent` from histograms.
- **M2. Unbounded list APIs [verified]:**
  - `/v1/agents`, `/v1/pods`, `/v1/secrets`, `/v1/api-keys` (`routes/auth.py:705`, which loads every key including revoked ones), `/v1/webhooks`, `/v1/projects` and `/v1/quotas`.
  - `/v1/quotas` (`routes/projects_webhooks.py:442-460`) gathers k8s LISTs and 4 DB queries per org all at once. With hundreds of orgs that exhausts the 15-connection DB pool.
  - Fix: add pagination, and use one `GROUP BY namespace` query for usage.
- **M3. Inbound SIP [verified]:** every `participant_joined` without agent metadata lists every LiveKit SIP dispatch rule (`routes/public.py:890-893`). That is O(rules) per inbound call. Cache rules with a short TTL.
- **M4. CLI [reported by sub-review, spot-checked]:** `sessions list` and `audit list` have no cursor, there is no streaming audit export, and every call opens a new HTTP connection.
- **M5. CRD arrays [reported by sub-review]:** `env`, `secretRefs`, `tolerations` and similar arrays have no `maxItems`. The risk is low because the gateway writes them, but object size can creep toward etcd's 1.5 MB limit.

---

## 5. Checked and not a problem

- **VoiceAgent status:** bounded scalar fields only, and patched only when they change (`main.py:532-538,630-633`).
- **No per-session Kubernetes objects:** no Secrets, Services or ConfigMaps per session. The tenant quota sets `services: "0"`, so there is no EndpointSlice churn. Code ConfigMaps are one per agent (plus one per canary).
- **ValidatingAdmissionPolicy:** matches only RoleBindings and Namespaces, and is gated by the gateway username. It is not evaluated on pod create.
- **Migrations:** serialized with `pg_advisory_xact_lock`. The only problem is where they run (G5).
- **Retention and reaper:** single-flight across replicas through Redis `SET NX` locks. The problems are batching and lock TTL (P6), and the reaper's window (G7).
- **API-key `last_used_at`:** touched at most once a minute, not on every request (`db.py:204-213`).
- **Warm-pod claim:** atomic Lua, O(1) per claim, apart from the Cluster limitation in R1.

---

## 6. Suggested order of work

1. **Stop the operator amplification.** Set a server-side label selector (O2). Reconcile from a watch-fed index with per-agent coalescing (O1). Use a bounded worker pool for demand messages (O3). Create pods concurrently with a cap (O5). This is the biggest single gain and protects the apiserver for everyone else in the cluster.
2. **Decouple the gateway from its dependencies.**
   - Local-only `/readyz` (G6).
   - A shared pub/sub subscriber and a blocking, sized Redis pool (G3).
   - Sized DB pools behind PgBouncer (P1).
   - An informer cache for VoiceAgents and pods (G1, D1).
3. **Take Postgres off the hot path.**
   - Redis counters for quotas (P2).
   - SQL-filtered or cached webhook matching (P3).
   - Idempotent single-statement timeline inserts (P4).
   - Rollups instead of `COUNT(*)` (P5).
4. **Make data growth survivable.**
   - Time-partition `audit_logs`, `session_events`, `sessions` and `webhook_deliveries`.
   - Batched or partition-drop retention (P6).
   - Keyset pagination and streaming export everywhere (A1, U1, M2, D2).
5. **Operational hardening.**
   - Migrations as a Job (G5).
   - WebSocket draining on rollout (H1).
   - HPA, PDB and zone spread (H2).
   - HA Redis with `maxmemory` + `noeviction` and Cluster-safe Lua keys (R1).
   - External HA Postgres (P1).
   - Pull policy by digest (K2).
   - Realistic quota defaults (H8).
6. **Reduce per-call pod churn** where tenancy allows (K1), and right-size SIP, TURN and LiveKit (H9).

*Method: static review of the code and the installed library sources (kopf 1.45.2, redis-py 8.2.0, kubernetes_asyncio 36.1.0, SQLAlchemy 2.1.9). Nothing was load-tested or EXPLAIN-ed. Throughput numbers are back-of-envelope estimates from the code paths cited.*
