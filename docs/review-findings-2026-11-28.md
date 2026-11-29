# Voiceplane Review Findings — Combined Report (2026-11-28)

- **Date:** 2026-11-28
- **Target commit:** `ee13383` on `main` (with focused attention on the two most recent commits, `ee13383` and `95df7b4`)
- **Sources combined:**
  - `claude-report.md` (cited as **C:**)
  - `docs/agy-report.md` (cited as **A:**)
- **Verification:** Every finding from both reports (all 24 from **C:** and all 63 from **A:**) was verified directly against `HEAD` (`ee13383`) and the `.venv` runtime (`pipecat==1.17.0`, `kopf==1.45.2`). Overlapping items are merged, discrepancies between the two reports are resolved from source, and severities are calibrated against the rubric in `docs/review-findings-2026-11-27.md`.
- **Excludes:** Already-tracked Low/deferred items in `docs/review-findings-2026-11-27.md`, except where a row marked Done/Fixed/Partial has an open gap or regression (noted per finding).
- **Severity rubric:**
  - **CI Blocker:** Currently breaking CI on `main` and blocking `release.yml`.
  - **Critical:** Cross-tenant account takeover or data exposure, or a platform-wide outage under normal operation.
  - **High:** Live calls dropped, clobbered, or misrouted; silent production code/data corruption; broken rollback, upgrade, failover, or air-gapped deploys; tenant credential persistence after deletion; broken release/supply-chain gates; or cross-tenant UI action hazards.
  - **Medium:** Wrong behavior in realistic edge cases, pod/session/namespace leaks, stale canary/single-replica credentials or drains, quota/usage drift, operator races/finalizers/backoff bugs, or dashboard RBAC/pagination/UX regressions.
  - **Low:** Narrow races, hardening, minor CLI/UI/Helm/Nginx/doc drift, and lint/test/CI hygiene.

---

## Summary

| Severity | Count | Status | Notes |
|---|---:|---|---|
| CI Blocker (Fix First) | 2 | **Done (2/2)** | `oxlint` 0 errors/0 warnings; all 5 Docker images pass Trivy HIGH/CRITICAL |
| Critical | 1 | **Done (1/1)** | Elevated from **A:H-1** under cross-tenant exposure rubric |
| High | 19 | **Done (19/19)** | All 5 overlapping + 14 unique findings fixed with regression tests |
| Medium | 31 | **Done (31/31)** | All 6 merged groups + 25 unique findings fixed with regression tests |
| Low & Hygiene | 22 | **Done (22/22)** | All 22 findings fixed; 0 pytest deprecation warnings, 0 oxlint warnings, `ruff format` enforced |
| **Total** | **75** | **75/75 Done** | Merged from 24 (**C:**) + 63 (**A:**) findings across 11 overlap groups |

### Fix Verification Summary (2026-11-28)

All 75 findings above have been fixed in the working tree with regression tests in:
- `tests/unit/test_review_fixes_2026_11_28_gateway.py` (26 tests)
- `tests/unit/test_review_fixes_2026_11_28_db.py` (13 tests)
- `tests/unit/test_review_fixes_2026_11_28_operator.py`
- `tests/unit/test_review_fixes_2026_11_28_runner_cli.py`
- `tests/unit/test_review_fixes_2026_11_28_chart.py`
- `dashboard/src/app/useClusterData.test.ts`, `dashboard/src/pages/reviewFixes.test.tsx`, `dashboard/src/pages/sessionList.test.ts`, `dashboard/src/pages/useSessionList.test.ts`

**Verification run:**
- `ruff check packages tests examples scripts` & `ruff format --check packages tests examples scripts`: passed (153 files formatted, 0 errors).
- `pytest -q` (SQLite + PostgreSQL 16 via Docker): **638 passed, 0 failed**, 0 deprecation warnings (5 live-cluster kind E2E tests run separately below).
- `make helm-lint` (default, full, Mode C, kind) & `scripts/gen_values_schema.py --check`: passed (0 errors).
- Dashboard `npm run lint` (`oxlint`): **0 errors, 0 warnings**; `npm run typecheck`: passed; `npm test` (`vitest`): **52/52 passed**; `npm run build`: passed with zero warnings (main entry chunk reduced from 1.22 MB to 82.65 kB).
- Remote VPS Docker + Trivy check: all 5 images (`operator`, `gateway`, `runner-base`, `dashboard`, `example-livekit-agent`) built from digest-pinned bases and passed `trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1` with **0 findings**.
- Remote VPS `kind` Enterprise E2E (`deploy/kind/scripts/kind-e2e-enterprise.sh`): **5/5** enterprise tests passed (multi-replica Postgres + durable webhooks + analytics, Dex OIDC PKCE, Keycloak SAML 2.0, Asterisk SIP/RTP/DTMF/transfer, LiveKit Egress S3 recording), plus `helm upgrade` (pre-upgrade migrations hook + hook Secret) and `helm rollback` + `helm test` all passed.

### Baseline Automated Checks

| Check | Result | Notes |
|---|---|---|
| `pytest` (full suite with Docker/Postgres) | Passed | **556 passed, 0 skipped** (**C:**). Sandbox without Docker/Postgres: 533 passed, 28 skipped, 120 deprecation warnings (**A:**). |
| `ruff check packages tests examples scripts` | Passed | 0 errors |
| `ruff format --check packages tests` | Drift | 40 files would be reformatted; CI does not enforce formatting (**C:**) |
| `make helm-lint` (default, full, Mode C, kind) | Passed | 0 errors |
| `python scripts/gen_values_schema.py --check` | Passed | `values.schema.json` matches `values.yaml` |
| Dashboard `tsc && tsc -p e2e` | Passed | 0 errors |
| Dashboard `vitest` (`npm test`) | Passed | 8 files, 37/37 passed |
| Dashboard `npm audit --omit=dev` | Passed | 0 vulnerabilities (**C:**) |
| Dashboard `vite build` | Passed | Warning: 1.22 MB monolithic entry chunk `index-*.js` (**A:**) |
| Dashboard `npm run lint` (`oxlint`) | **Failed** | **1 error** (`playground-fixes.spec.ts:73`), 22 `set-state-in-effect` warnings |
| GitHub CI on `main` | **Red (last 3 pushes)** | Fails on `Dashboard Lint, Tests & Build` (**CI-1**) and `Docker Build Check (dashboard)` Trivy scan (**CI-2**) |

**Verified clean (no drift):**
- `charts/voiceplane/crds/voiceagent-crd.yaml` matches `packages/common/voiceplane_common/crd.py` across spec and canary fields/bounds (**A:**).
- `charts/voiceplane/values.schema.json` matches `scripts/gen_values_schema.py` (**A:**).
- `charts/voiceplane/templates/rbac.yaml` host-network RBAC and `ValidatingAdmissionPolicy` match `packages/operator/voiceplane_operator/host_network.py` (**A:**).
- No secrets found in git history; `.env` and `AGENTS.md` were never committed, and `.dockerignore` excludes `.env` (**C:**).

### Key Reconciliations Between Reports

| Combined ID | Source Ratings | Resolution from Code Verification |
|---|---|---|
| **CRIT-1** | **A:H-1** (not in C:) | Confirmed and elevated to **Critical**: any tenant `admin` in another org can take over/delete empty-scope (`[]`) users left behind by `delete_project`, and any tenant `viewer` (broader than **A:**'s "operator") can list revoked empty-scope API key metadata (`name`, `keyPrefix`, `createdBy` email). |
| **H-3** | **C:M-6**, **A:H-12** | Confirmed at **High**. Comparing fixes: **C:**'s hook-owned Secret works in GitOps/offline renders and keeps slow migrations off the `startupProbe`; **A:**'s `lookup` skip fails in GitOps/`helm template` (**L-16**). Prefer a hook-owned Secret (optionally paired with a `lookup` guard for bundled Postgres). |
| **H-4 / H-5** | **C:H-2** + **C:M-1**, **A:H-3** | Split into two adjacent **High** items (distinct causes/fixes). Verified why **RES-2** was marked Done in the 11-27 doc: `/readyz` returns HTTP 200 (`degraded`) on DB/Redis error instead of 503, stopping kubelet failures, but still runs sequential 1s+1s pings inline (with no metrics/logs), tripping `drain.py`'s 2s timeout. |
| **H-6** | **C:M-3**, **A:H-4** | Confirmed at **High** with refined race mechanics: if Session C already claimed the pod before Session A's retry runs `RELEASE_POD_LUA`, `pod_owner_key == C` makes Lua return `0`. Clobbering Session C occurs via the TOCTOU window where A's retry passes Lua while `owner == nil` (`WARM`) and C claims during the async awaits in `pool_manager.py:391-430`. Also confirmed **A:**'s `recycle_if_unowned` `pod_meta_key` bug. |
| **H-19** | **C:L-10**, **A:H-21** | Confirmed at **High**. **C:**'s claim `"Display only; actions use each row's own namespace"` is inaccurate: `Secrets.tsx` `openRawEdit`+`handleCreateRaw` writes Org A's secret name into Org B (`targetNs`), `Sip.tsx` submits Org A's agent name into Org B (`queryNs`) on dispatch-rule creation, and `Secrets` Delete / `Sip` Dialout / `Playground` Connect act on Org A while the UI header shows Org B. |
| **M-28** | **C:L-9**, **A:H-17** (+ **A:M-24** #2) | Calibrated to **Medium**: no data loss, but hitting an exact page boundary (50/99/148 sessions, compounded by `useSessionList.ts` resetting `hasMore=true` every 4s at 50 sessions) permanently locks legacy `limit` mode, caps history at 1,000 rows, shows a false gateway warning, and polls up to 1,000 rows every 4s. |
| **M-29 / M-30** | **A:H-19**, **A:H-20** | Confirmed and calibrated to **Medium** under the unified rubric (UX/role regressions; backend/API/CLI unaffected). Added verified backend/UI coupling nuance on **M-30**: tenant-scoped `operator`s must supply `trunkIds` to create dispatch rules, which `Sip.tsx` only populates from admin-only `GET /sip/trunks`. |

---

## 0. Immediate CI & Release Blockers (Fix First)

`release.yml` gates on `ci.yml`, so **no release can ship until both are fixed.**

### CI-1. `oxlint` fails on `dashboard/e2e/playground-fixes.spec.ts` (`no-setter-return`)
- **Sources:** **C:CI-1**, **A:CI-1**
- **Where:** `dashboard/e2e/playground-fixes.spec.ts:72-80`
- **Issue:** The property descriptor's `set:` uses a concise arrow body returning the result of `desc.set!.call(...)`, triggering `eslint(no-setter-return)` and failing the `Dashboard Lint, Tests & Build` CI job.
- **Fix:** Use a block body: `set: (fn) => { desc.set!.call(this, ...); }`.

### CI-2. Dashboard container image fails the Trivy vulnerability scan
- **Sources:** **C:CI-2**
- **Where:** `dashboard/Dockerfile:11` (`nginx/nginx-unprivileged:1.30-alpine`), `.github/workflows/ci.yml:198-200, 219-228`
- **Issue:** Unlike `deploy/docker/python.Dockerfile:65-67` (which runs `apt-get upgrade`), `dashboard/Dockerfile` does not upgrade Alpine packages. Trivy fails `Docker Build Check (dashboard)` (red since `d374d6c`) on six fixable HIGH CVEs in `libxml2` `2.13.9-r3`: `CVE-2026-11979` and `CVE-2026-86138/86139/86140/86142/86143` (fixed in `r4`/`r5`).
- **Fix:** Add `RUN apk upgrade --no-cache` in the runtime stage (temporarily as `USER root`, then switch back to the unprivileged user), or pin a patched base image digest (see **M-26**).

---

## 1. Critical Severity

### CRIT-1. Cross-tenant account takeover and PII leak for empty-scope (`[]`) users and API keys
- **Sources:** **A:H-1** *(verified & elevated to Critical)*
- **Where:**
  - `packages/gateway/voiceplane_gateway/auth_service.py:199-211` (`can_manage_scoped_resource`)
  - `packages/gateway/voiceplane_gateway/db.py:168-187, 853-858, 1192-1197, 1466-1478` (`_ns_subset_clause`, `list_users`, `list_api_keys`, `delete_project`)
  - `packages/gateway/voiceplane_gateway/routes/auth.py:576-588, 641, 708, 740, 746-752, 819`
- **Mechanism:** Deleting a project (`db.py:1466-1471`) removes its namespace from single-org users' `allowed_namespaces_json`, leaving `"[]"`. `can_manage_scoped_resource` returns `all(ns in principal.allowed_namespaces for ns in resource_namespaces)`, which is vacuously `True` for `[]`. Both `list_users` (`db.py:856`) and `list_api_keys` (`db.py:1195`) also pass `allow_empty=True` to `_ns_subset_clause`.
  - **Account takeover:** Any non-`system_admin` tenant `admin` in any other org can list (`GET /v1/admin/users`), reset passwords for local accounts, toggle `isActive`, reassign `allowedNamespaces` into the attacker's org (`PATCH /v1/admin/users/{id}`), or delete (`DELETE /v1/admin/users/{id}`) any empty-scope user with `role <= admin`.
  - **API key metadata leak:** Although `delete_project` (`db.py:1472-1478`) revokes keys left with `[]`, `GET /v1/api-keys` (`routes/auth.py:740, 746-752`) only requires `min_role="viewer"` and defaults to `includeRevoked=True`, exposing `name`, `keyPrefix`, and `createdBy` email across tenants. (SCIM already guards against this via `bool(namespaces)` at `routes/scim.py:146` and `allow_empty=False` at `db.py:906`.)
- **Fix:** Change `can_manage_scoped_resource` to `return bool(resource_namespaces) and all(ns in principal.allowed_namespaces for ns in resource_namespaces)`, and pass `allow_empty=False` in `list_users` and `list_api_keys`. Restrict empty-scope records to `system_admin` (or `*`-scoped admins).

---

## 2. High Severity

### Security & Tenant Isolation

#### H-1. `delete_project` does not strip or revoke tenant-scoped SCIM tokens
- **Sources:** **A:H-2**
- **Where:** `packages/gateway/voiceplane_gateway/db.py:1429-1497` (`delete_project`), `db.py:3508-3533` (`ScimTokenRow`)
- **Mechanism:** `delete_project` cleans `UserRow`, `ApiKeyRow`, `WebhookRow`, `OrgQuotaRow`, `OrgUsageMonthlyRow`, `AuditLogRow`, sessions, events, recordings, and revisions, but never touches `ScimTokenRow`. If another organization later reuses that namespace name, the deleted tenant's SCIM token retains full SCIM CRUD access over the new tenant's IdP-managed users.
- **Fix:** In `delete_project`, strip `namespace` from `ScimTokenRow.allowed_namespaces_json` and set `revoked_at = now` whenever the remaining list becomes empty (matching `ApiKeyRow` at `db.py:1472-1478`).

---

### Migrations, Rollback & Gateway Drain

#### H-2. `helm rollback` (and rescheduled old pods during rollout) crash-loops the gateway after migration `0010`
- **Sources:** **C:H-1** *(reproduced)* — *regression/gap in **GW-4** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/migrations_runner.py:37-47`, `db.py:392-401`, `main.py:399`, `migrations/versions/0010_scaling_indexes_usage_rollup_webhook_leases.py:3, 31`
- **Mechanism:** Every gateway startup runs `command.upgrade(cfg, "head")`. Once the `pre-upgrade` Job stamps `0010_scaling_usage_leases`, any pod running the previous release's migrations directory fails lifespan startup with `CommandError: Can't locate revision identified by '0010_scaling_usage_leases'` and crash-loops. This breaks `helm rollback`, `helm upgrade --atomic` rollbacks, and any old-release pod rescheduled mid-rollout (node drain, OOM), contradicting 0010's docstring (`"previous release keep working"`).
- **Fix:** Before calling `command.upgrade(cfg, "head")`, check whether the DB's current revision is unknown to the local `ScriptDirectory` (a newer additive schema); if so, log a warning and continue startup. Until that ships, document `alembic stamp` as a required rollback step.

#### H-3. `gateway-migrations` `pre-upgrade` hook reads the previous release's DB Secret
- **Sources:** **C:M-6**, **A:H-12** — *gap in **GW-4** (11-27)*
- **Where:** `charts/voiceplane/templates/gateway-migrations.yaml:4-9, 84-123`, `charts/voiceplane/templates/_helpers.tpl:1481-1528`, `charts/voiceplane/templates/secrets.yaml:24-26`, `charts/voiceplane/charts/postgresql/templates/secrets.yaml:15-19`
- **Mechanism:** Helm executes `pre-upgrade` hooks *before* updating regular release Secrets (`<release>-secrets` and `<release>-postgresql`). When rotating an external DB password/URL in `gateway.databaseUrl` (chart-managed Secret) or changing bundled `postgresql.auth.{password,postgresPassword}`, the migrations Job authenticates with the old Secret:
  - If the old credentials were revoked, the Job fails, aborting `helm upgrade` (and every retry fails the same way).
  - If the old DB is still reachable, the Job silently migrates the wrong database and exits `0`.
  *(External `gateway.databaseFromSecret: true` is unaffected when updated beforehand.)*
- **Fix:** Have the `pre-upgrade` hook render its own hook-managed Secret (`hook-weight: "-10"`, deleted on `before-hook-creation,hook-succeeded,hook-failed`) carrying the incoming DB URL/credentials so both cluster-access and GitOps/`helm template` upgrades work and slow migrations stay off `startupProbe`. Optionally also detect bundled-PG password drift via `lookup` (and document `--no-hooks` / `migrationsJob.enabled=false` as an escape hatch).

#### H-4. Probe-triggered restart permanently zombifies gateway pods via persistent `/tmp` drain marker
- **Sources:** **C:H-2**, **A:H-3** (part 1) — *regression in **OPS-1** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/drain.py:19, 27-29`, `packages/gateway/voiceplane_gateway/main.py:627-631`, `charts/voiceplane/templates/gateway.yaml:148-160, 174-176`
- **Mechanism:** The `preStop` hook (`python -m voiceplane_gateway.drain`) writes `/tmp/voiceplane-gateway-draining` onto the Pod's `tmp` `emptyDir` volume, which **survives container restarts** inside the same Pod, and nothing ever unlinks `DRAIN_FILE`. Kubelet invokes `preStop` before restarting a container on a liveness or startup probe failure; the restarted container then passes `/healthz` (`200`) while failing `/readyz` (`503 "draining"`) forever. The Deployment never replaces a `Running`/`NotReady` pod, permanently removing one replica per restart.
- **Fix:** Unlink `DRAIN_FILE` at gateway lifespan startup (or store drain state in process memory via a local internal drain endpoint).

#### H-5. Slow `/readyz` dependency pings abort `preStop` drain early and drop live calls
- **Sources:** **C:M-1** *(reproduced)*, **A:H-3** (part 2) — *gap in **OPS-1** & **RES-2** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/drain.py:32-56`, `packages/gateway/voiceplane_gateway/main.py:609-637`
- **Mechanism:** `/readyz` pings Redis (`timeout=1.0`) and Postgres (`timeout=1.0`) sequentially (`main.py:621-626`), while `drain.py:34` polls `/readyz` with `timeout=2` and returns `None` on any error or timeout. The loop `while remaining and ...` (`drain.py:53`) treats `None` as `0` active WebSockets. During any dependency blip or >2s event-loop stall, `drain.py` exits after ~5s instead of waiting up to the 585s budget, and SIGTERM drops every proxied WebSocket and telephony call. *(Note on **RES-2**: `/readyz` now returns HTTP 200 `"degraded"` instead of 503 on dependency failure, preventing kubelet readiness failure, but still executes the blocking sequential pings inline—and emits neither metrics nor logs despite its comment at `:617-618`.)*
- **Fix:** Treat `None` in `drain.py` as "unknown, keep waiting until `budget_seconds` expires", and expose active WebSocket count on a dependency-free endpoint (or remove blocking dependency pings from `/readyz` altogether as originally specified in **RES-2**).

---

### Pool Management & Session Lifecycle

#### H-6. `RELEASE_POD_LUA` returns `1` when `pod_owner_key` is missing, killing healthy warm pods, breaking `recycle_if_unowned`, and risking active-call clobbering
- **Sources:** **C:M-3** *(mechanism reproduced)*, **A:H-4** — *regression/gap in **POD-5** (11-27)*
- **Where:**
  - `packages/common/voiceplane_common/state.py:135-148` (`RELEASE_POD_LUA`)
  - `packages/gateway/voiceplane_gateway/pool_manager.py:233-245, 374-435` (`recycle_if_unowned`, `release_pod`)
  - `packages/gateway/voiceplane_gateway/session_lifecycle.py:142-186` (`release_session_pod`, `retry_pending_releases`)
- **Mechanism:**
  1. In `RELEASE_POD_LUA`, `if owner and owner ~= ARGV[2] then return 0 end` returns `1` when `pod_owner_key` is `nil` (e.g., pod already returned to `WARM`). A retried or duplicate release then executes `release_pod`'s entire tail (`pool_manager.py:391-434`), terminating a healthy `WARM` pod (under `NEVER`/revision change) or re-patching `WARM`. If a new Session C claims the pod (`ACTIVE`) during the async awaits in `pool_manager.py:391-430` after A's retry passed Lua with `owner == nil`, A's `patch_pod_state(TERMINATED|WARM)` overwrites C's `ACTIVE` label and deletes `pod_meta_key`, causing the operator or reaper to kill C's live call.
  2. Because Lua returns `1` for unowned pods, the `if retry and not released: recycle_if_unowned(...)` branch (`session_lifecycle.py:162-163`) is dead for unowned pods.
  3. Even once Lua returns `0`, `recycle_if_unowned` (`pool_manager.py:238-241`) checks `redis.exists(pod_owner_key, pod_meta_key)`. If the original release deleted `pod_owner_key` in Lua (`:374`) but failed before `:429` (`redis.delete(pod_meta_key)`), `pod_meta_key` still exists, causing `recycle_if_unowned` to return `False` while `retry_pending_releases` (`session_lifecycle.py:182`) unconditionally `HDEL`s the retry entry—permanently orphaning the pod.
- **Fix:** In `RELEASE_POD_LUA`, return `0` when `not owner` (or `not owner and SISMEMBER(KEYS[2], ARGV[1]) == 0`). In `recycle_if_unowned`, check `pod_owner_key` and membership in `warm_pool_key` (not `pod_meta_key`), and delete `pod_meta_key` before patching to `TERMINATED`.

#### H-7. `complete_session` commits status before inserting the completion timeline event, allowing cleanup to be permanently skipped
- **Sources:** **A:H-5**
- **Where:** `packages/gateway/voiceplane_gateway/db.py:597-649` (`complete_session`), `packages/gateway/voiceplane_gateway/session_lifecycle.py:209-310` (`finish_session`)
- **Mechanism:** `complete_session` commits `SessionRow.status` at `db.py:599`, then runs a second transaction (`:606-648`) to insert `session.<status>` into `session_events` (re-raising `IntegrityError` after 8 retries or any transient DB error). If that second step (or `get_session` at `:649`) raises, `finish_session` aborts before stopping the runner, releasing the pod (or queuing `RELEASE_RETRY_KEY`), cleaning tokens/quota/rooms, or emitting webhooks. Subsequent retries receive `None` from `complete_session` because `SessionRow.status` is already non-`active`.
- **Fix:** Wrap the post-commit completion event insert in `complete_session` with `try/except Exception:` and a warning log so `complete_session` always returns the committed `SessionRecordResponse`.

#### H-8. Reaper recycles timed-out `Cooldown` pods back to `WARM` without `/stop`, and `finish_session` uses stale `session` metadata
- **Sources:** **A:H-6**
- **Where:** `packages/gateway/voiceplane_gateway/main.py:285-308` (`reap_orphaned_sessions_once`), `packages/gateway/voiceplane_gateway/session_lifecycle.py:142-164, 209, 237, 240, 249-284`, `packages/gateway/voiceplane_gateway/pool_manager.py:393-427`
- **Mechanism:**
  1. `reap_orphaned_sessions_once` calls `finish_session(..., status="timeout", delete_livekit_room=True)` with default `stop_runner=False`, and `release_session_pod` does not force `ReusePolicy.NEVER` on non-`completed` statuses. For `Cooldown` agents, timed-out/hung pods still running the old bot are returned to `warm_pool_key`, causing `409`s or dirty state on the next call.
  2. `finish_session` passes the caller-supplied `session` (rather than `updated` returned by `complete_session` at `:209`) to `release_session_pod`, `_release_retry_entry`, and `meta` (for LiveKit/Daily room deletion), acting on stale `podName`/`revision`/`metadata` if updated after fetch.
- **Fix:** Pass `stop_runner=(reason == "session_max_duration_exceeded")` in the reaper, force `ReusePolicy.NEVER` in `release_session_pod` when `updated.status != "completed"`, and use `updated` throughout `finish_session`.

---

### Runner & CLI

#### H-9. `SessionTimelineObserver` duplicates every Pipecat 1.17 broadcast frame, corrupting turn counts and timelines
- **Sources:** **A:H-7** *(verified against `.venv` `pipecat==1.17.0`)*
- **Where:** `packages/runner/voiceplane_runner/timeline.py:398-408, 452-470, 547-655`
- **Mechanism:** Pipecat 1.17 broadcasts `UserStartedSpeakingFrame`, `UserStoppedSpeakingFrame`, `BotStartedSpeakingFrame`, `BotStoppedSpeakingFrame`, `InterruptionFrame`, `FunctionCallInProgressFrame`, `FunctionCallResultFrame`, and `FunctionCallCancelFrame` as **two distinct frame instances** (`DOWNSTREAM` + `UPSTREAM`) with different `frame.id`s linked by `frame.broadcast_sibling_id`. Both directions fire with `data.first_push=True` across `PipelineSource`/`PipelineSink`. `on_push_frame` only dedups on `data.first_push` and `frame.id` (unlike Pipecat's own `speaking_observer.py:123` and `function_call_observer.py:164`), causing every real Pipecat call to double-increment `_turn_index`, emit duplicate `*.stopped` events with `durationMs: None`, and duplicate interruption and tool events (with the duplicate `tool.completed` reporting `durationMs: 0`).
- **Fix:** Skip broadcast siblings where `getattr(frame, "broadcast_sibling_id", None) is not None and data.direction != FrameDirection.DOWNSTREAM` (or record both `frame.id` and `broadcast_sibling_id` in `_seen_frame_ids`).

#### H-10. Session-clobbering race, stuck `ACTIVE` pod, and POD-10 regression in runner pre-connect timeout and `/stop`
- **Sources:** **A:H-8**
- **Where:** `packages/runner/voiceplane_runner/server.py:260-306, 633-668, 672-720, 897-902`, `packages/runner/voiceplane_runner/cli.py:103-132`
- **Mechanism:**
  1. `_watch_inbound_connect` clears `self._active_request = None` (`:278`) while keeping `state = ACTIVE` and `_active_session_done` unset, then awaits `_notify_gateway_complete` (`:284-289`). If `/stop` arrives during that callback, `self._active_request is pending_req` (`None is None`) matches (`:654`), flips `state = WARM` (on `Cooldown`), and sets `_active_session_done`. Session B can then `/activate`; when Session A's `_watch_inbound_connect` resumes at `:292-298`, it lacks an identity guard and overwrites Session B's `state` and `_active_session_done`.
  2. Neither pre-connect path wraps `_notify_gateway_complete` in `try/finally` or tracks it in `self._cleanup_tasks`. If the gateway's 10s `/stop` client times out during the ~42s callback retry loop and ASGI cancels the handler at `:647`, `:651-665` never runs (`_connect_watchdog_task` was already cancelled at `:600`), permanently stranding the pod in `ACTIVE`. On a second SIGTERM (`cli.py:117-132`), untracked pre-connect callbacks are also cut off after `begin_drain`'s 5s wait.
  3. Both paths reset to `WARM` *after* `_notify_gateway_complete`, re-introducing the **POD-10** `409` race on `Cooldown` pods.
- **Fix:** Route both pre-connect termination paths through `_spawn_cleanup` / `_finish_session` / `_release_session` so every session exit shares identity-guarded, `try/finally`-protected cleanup and transitions to `WARM` before notifying the gateway.

#### H-11. Image-less `--bot-file` deploys and canaries fail with HTTP 422
- **Sources:** **A:H-9** *(reproduced in `.venv`)*
- **Where:** `packages/cli/voiceplane_cli/config.py:307-309, 383-391`, `packages/cli/voiceplane_cli/main.py:515-525, 1018-1025, 1063, 1319-1326`, `packages/common/voiceplane_common/models.py:256, 321`, `packages/common/voiceplane_common/crd.py:205`, `packages/gateway/voiceplane_gateway/routes/private.py:230-231, 616-617`
- **Mechanism:** Deploying a new agent or canary via `--bot-file` or a `voiceplane.toml` without `image` bypasses local Pydantic validation via `object.__setattr__(spec, "image", "")` and posts `{"spec": {"image": "", ...}, "botCode": "..."}` expecting the gateway (`private.py:230-231, 616-617`) to substitute `default_runner_image`. However, `AgentUpsertRequest.spec` and `AgentCanaryRequest.spec` validate directly against `VoiceAgentSpec` (`image: min_length=1`), so FastAPI rejects the request with HTTP 422 (`string_too_short`) before the route runs.
- **Fix:** Allow empty `spec.image` on `AgentUpsertRequest` and `AgentCanaryRequest` when `botCode` is provided (via a request-side spec model or model validator), while keeping `VoiceAgentSpec.image` non-empty for persisted CRDs.

---

### Helm Chart, CI/Release & Documentation

#### H-12. Valkey Sentinel omits `voiceplane.io/credentials-digest` — HA Redis password rotation breaks failover
- **Sources:** **A:H-10** — *gap in **OPS-4** (marked Fixed in 11-27)*
- **Where:** `charts/voiceplane/templates/subchart-values/rendered/before/subcharts/server-credential-annotations.yaml:18-24` (and vendored `charts/voiceplane/charts/valkey-1.0.0.tgz`)
- **Mechanism:** `server-credential-annotations.yaml` injects `voiceplane.io/credentials-digest` into `valkey.podAnnotations` and `valkey.haproxy.podAnnotations`, but omits `valkey.sentinel.podAnnotations`. Verified in `valkey-1.0.0.tgz`: `sentinel-statefulset.yaml` supports `.Values.sentinel.podAnnotations`, its built-in `checksum/secret` does not cover `usersExistingSecret`, and `sentinel-start.sh` reads the password only at startup. Rotating `redis.password` in HA Valkey leaves Sentinel authenticating with the old password (`WRONGPASS`).
- **Fix:** Inject `voiceplane.io/credentials-digest` into `valkey.sentinel.podAnnotations` whenever `dig "sentinel" "enabled" false $v` is true.

#### H-13. `global.imagePullSecrets` is ignored by `postgresql`, `livekit-server`, and `egress`
- **Sources:** **A:H-11** *(verified against vendored charts & `helm template`)*
- **Where:** `charts/voiceplane/charts/postgresql/templates/primary/statefulset.yaml:46-51`, `charts/voiceplane/templates/livekit-server-support.yaml:40-53, 108-121`, `charts/voiceplane/values.yaml:9-11`, `charts/voiceplane/README.md:302-316`, `docs/deployment.md:402-411`
- **Mechanism:** Only first-party templates and `valkey` honor `global.imagePullSecrets`. `postgresql` reads only `.Values.image.pullSecrets`, `livekit-server` reads only `.Values.imagePullSecrets`, and upstream `egress` has no `imagePullSecrets` Deployment field at all (while the chart-managed `livekit-server` and `egress` ServiceAccounts in `livekit-server-support.yaml` omit `imagePullSecrets`). Private-registry and air-gapped deploys fail with `ImagePullBackOff`.
- **Fix:** Add `{{- include "voiceplane.imagePullSecrets" . }}` to the `livekit-server` and `egress` ServiceAccounts in `livekit-server-support.yaml`, and merge `.Values.global.imagePullSecrets` with `.Values.image.pullSecrets` in `charts/postgresql/templates/primary/statefulset.yaml`.

#### H-14. `release.yml` builds PyPI packages without verifying/syncing versions against the release tag
- **Sources:** **A:H-13**
- **Where:** `.github/workflows/release.yml:158-204`, `packages/{common,runner,cli}/pyproject.toml:7`
- **Mechanism:** Docker tags and `helm package` use `needs.meta.outputs.version`, whereas `pypi-build` does not depend on `meta` and runs `uv build` directly against `packages/*/pyproject.toml` (all hardcoded `version = "0.1.0"`). Tagging `v0.2.0` builds `0.1.0` wheels and collides on PyPI. Additionally, `pypi-publish.needs` (`:186`) omits `helm`.
- **Fix:** Depend `pypi-build` on `meta`, assert all published `packages/*/pyproject.toml` versions match `needs.meta.outputs.version` on `v*` tags, and add `helm` to `pypi-publish.needs`.

#### H-15. `publish-image` pushes release-tagged images to GHCR *before* the Trivy vulnerability gate runs
- **Sources:** **A:H-14**
- **Where:** `.github/actions/publish-image/action.yml:54-81`, `.github/workflows/ci.yml:182-200`
- **Mechanism:** `docker/build-push-action` (`:54-70`) pushes `:${{ inputs.version }}` and `:${{ inputs.sha-tag }}` (`linux/amd64,linux/arm64`) to GHCR *before* `trivy-action` (`:72-81`) scans the digest. Because `ci.yml` builds/scans only `gateway`, `operator`, `runner-base`, and `dashboard` on `amd64` (omitting `example-livekit-agent` and `arm64`), a Trivy failure in `release.yml` leaves a vulnerable image published under the release tag.
- **Fix:** Push by digest only (or a staging tag), run Trivy before tagging, and apply the release tags + cosign signature only after Trivy passes. Add `example-livekit-agent` to `ci.yml`'s `docker` matrix.

#### H-16. `docs/deployment.md` Standard Production Install fails `productionGuard` and drops HTTPRoute API traffic
- **Sources:** **A:H-15**
- **Where:** `docs/deployment.md:35-46, 58-141` (vs `charts/voiceplane/templates/validate.yaml:184-191, 304-336`, `httproute.yaml:24-57`, `networkpolicy.yaml:259-286`)
- **Mechanism:** The primary production guide omits three required settings:
  1. `proxySharedSecret` in the `gateway.existingSecret` table (`:35-46`), rejected by `validate.yaml:304-336`.
  2. `gateway.recordingStorage.backend: s3|gcs` alongside `replicas: 2` / `persistence.enabled: false` (`:58-71`), rejected by `validate.yaml:184-191`.
  3. `networkPolicy.gatewayIngressPeers` for `gateway-system`, causing `networkpolicy.yaml:259-286` to drop HTTPRoute traffic to `/ws`, `/v1`, `/auth`, `/scim`, and `/healthz`.
- **Fix:** Add all three to the production Secret table and `values-prod.yaml` example in `docs/deployment.md`.

---

### React Dashboard

#### H-17. `Agents.tsx` can silently overwrite live `bot.py` with a loading placeholder when `getAgentCode` fails
- **Sources:** **A:H-16**
- **Where:** `dashboard/src/pages/Agents.tsx:406-420, 453, 459-463, 597-601`, `packages/gateway/voiceplane_gateway/routes/private.py:182-200`
- **Mechanism:** Opening the Edit drawer for an inline-code agent sets `botCode = "# Loading bot.py from Kubernetes ConfigMap..."` (`:407`). If `getAgentCode` fails transiently, `.catch` does not clear `botCode`, while `.finally` resets `codeLoading = false`. Because the comment is valid Python (passing `ast.parse()`), saving edits on another tab overwrites production `bot.py` with the loading placeholder.
- **Fix:** Track `codeLoadError`, clear `botCode` to `""` on load failure, block saving while `codeLoadError` is set (until retry, template/file load, or switching to `image` mode), and cancel in-flight `getAgentCode` calls with `AbortController`.

#### H-18. `Secrets.tsx` clobbers `agentEnv` and `secretDigests` immediately after `configureProvider`
- **Sources:** **A:H-18**
- **Where:** `dashboard/src/pages/Secrets.tsx:247-272` vs `packages/gateway/voiceplane_gateway/routes/providers.py:429-495`, `packages/gateway/voiceplane_gateway/k8s_client.py:321-339`
- **Mechanism:** `configureProvider` already attaches `secretSetName`, updates `secretDigests`, and merges `agentEnv` into `spec.env`. Immediately afterward, `Secrets.tsx:258-272` checks the stale `scopedAgents` prop and sends a full-spec `api.upsertAgent` (without `expectedGeneration`), overwriting the newly written `agentEnv` and `secretDigests` and triggering a redundant rolling restart.
- **Fix:** Remove the redundant `api.upsertAgent` call (or gate strictly on `!res.attachedAgent`).

#### H-19. `useClusterData.ts` retains previous org's data across org switches (enabling cross-tenant actions), and `Playground.tsx` lacks staleness guards
- **Sources:** **A:H-21**, **C:L-10** *(verified; **C:**'s "display only" assessment disproved)*
- **Where:**
  - `dashboard/src/app/useClusterData.ts:58-62, 154-175, 203-211`, `dashboard/src/App.tsx:487, 537-603`
  - `dashboard/src/pages/Secrets.tsx:113-115, 178-187, 306, 353, 619`
  - `dashboard/src/pages/Sip.tsx:86-88, 152-164, 306-312, 348-360, 1146-1158`
  - `dashboard/src/pages/Playground.tsx:354, 996-997, 1184-1187, 1269-1281, 1419-1437, 1511-1553`
- **Mechanism:**
  1. **Cross-org stale state:** Switching `activeNs` remounts pages via `<div key={activeNs}>` immediately while leaving Org A's `agents`/`secrets`/`pods`/`sessions` in `useClusterData` state (and permanently if Org B's fetch fails). Pages that do not gate on `initialLoading` (`Secrets`, `Sip`, `Playground`, `Organizations`) render Org A's objects under Org B's header:
     - `Secrets.tsx` `openRawEdit` (`:178-187`) copies Org A's secret name into `rawName` and `handleCreateRaw` (`:306`) writes it to **Org B (`targetNs`)**; Delete (`:353`) deletes Org A's secret.
     - `Sip.tsx` dispatch-rule creation (`:306-312, 1152-1156`) selects Org A's agent name and submits it to **Org B (`queryNs`)**; Dialout (`:348-360`) calls Org A's agent.
     - `Playground.tsx` auto-selects Org A's `agents[0]` (`:354`) and starts a session in Org A (`:996-997`).
  2. **Unguarded `Playground.tsx` handlers:** Telephony `catch` (`:1184-1187`), `room.on(RoomEvent.Disconnected)` (`:1269-1281`), `pc.onconnectionstatechange` (`:1419-1437`), post-`setRemoteDescription`/`flushCandidates` (`:1511-1516`), and `handleConnect` `catch`/`finally` (`:1532-1553`) lack `isStale()` / `roomRef.current === room` / `pcRef.current === pc` guards, allowing a late error or disconnect from Call 1 to tear down Call 2.
- **Fix:** Tag cached cluster state with `ns` and return empty arrays whenever `data.ns !== activeNs` (clearing on org switch); guard all `Playground.tsx` `catch`/`finally`, LiveKit, and `RTCPeerConnection` handlers by connection generation and active ref identity.

---

## 3. Medium Severity

### Gateway, Migrations, Pool & Session Lifecycle

#### M-1. Single gateway replica on PostgreSQL gets no `preStop` drain
- **Sources:** **C:M-2** — *remaining gap in **OPS-1** (marked Done in 11-27)*
- **Where:** `charts/voiceplane/templates/gateway.yaml:74-78, 110, 148-156`, `charts/voiceplane/templates/_helpers.tpl:1465-1466` (`voiceplane.gatewayMulti`), `deploy/docker/python.Dockerfile:81`
- **Mechanism:** With `gateway.replicas=1` and external or bundled Postgres, the Deployment renders `RollingUpdate` (`maxUnavailable: 0`, `maxSurge: 25%`) and `terminationGracePeriodSeconds: 600`, so the surge pod becomes Ready before the old pod terminates—yet `gateway.yaml:148` only attaches `lifecycle.preStop` when `voiceplane.gatewayMulti` is true (`autoscaling.enabled || replicas > 1`). Because `uvicorn` runs without a graceful shutdown timeout, every rollout drops all live proxied WebSocket and telephony calls.
- **Fix:** Attach the `preStop` drain hook whenever the database is not SQLite.

#### M-2. Canary promote, rollback, and weight-0 abort delete the canary ConfigMap before `upsert_agent` succeeds
- **Sources:** **C:M-4** *(reproduced)*, **A:M-4** — *gap in **SPEC-2** / **SPEC-3** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/routes/private.py:377-402, 484-495, 584-593, 758-769`, `packages/operator/voiceplane_operator/pod_builder.py:276-283`
- **Mechanism:** `_write_stable_code` (`:401`, called by `rollback_agent` and `promote_agent_canary`) and `update_agent_canary`'s weight-0 abort path (`:587`) delete the canary ConfigMap *before* the guarded `upsert_agent` CR write. On a `409 AgentSpecConflictError` or any upsert failure, `_restore_stable_code` restores only the stable ConfigMap (and weight-0 abort has no rollback). The CR still references the deleted `canary.codeConfigMap` in a non-optional volume (`pod_builder.py:276-283`), causing new canary pods to hang in `FailedMount` and canary sessions to 504.
- **Fix:** Delete obsolete canary ConfigMaps only *after* `upsert_agent` succeeds.

#### M-3. Migration `0010` holds `ACCESS EXCLUSIVE` locks on large tables across every index build (and the documented workaround cannot work)
- **Sources:** **C:M-5** — *gap in **GW-4** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/migrations_runner.py:42-48`, `migrations/env.py:51-55`, `migrations/versions/0010_scaling_indexes_usage_rollup_webhook_leases.py:15-17, 44-65`, `routes/public.py:841-855`, `webhooks.py:435-450`
- **Mechanism:** `run_alembic_migrations` wraps the entire migration in one `engine.begin()` transaction. `batch.add_column` on `audit_logs` and `webhook_deliveries` (`:54-57`) acquires `ACCESS EXCLUSIVE` locks held across all five subsequent non-concurrent `op.create_index` builds (`:58-65`), blocking both reads and writes (including inline `webhook_deliveries` writes on `/start`). Furthermore, the docstring's instruction (`:15-17`) to pre-build indexes `CONCURRENTLY` is impossible for `ix_audit_logs_ns_ts`, since `audit_logs.namespace` does not exist prior to `0010` and adding it manually causes `batch.add_column` to fail.
- **Fix:** Split `ADD COLUMN` into its own revision; build indexes with `postgresql_concurrently=True` inside `autocommit_block()` using a session-level `pg_advisory_lock` and a `lock_timeout`.

#### M-4. Monthly usage rollup (`org_usage_monthly`) correctness, scheduling, and scale bugs
- **Sources:** **C:M-7** *(reproduced)*, **C:L-3** *(reproduced)*, **C:L-4**, **A:M-3** — *gaps in **DB-1** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/db.py:2376-2425` (`reconcile_org_usage`), `packages/gateway/voiceplane_gateway/main.py:156-197, 439-454`
- **Mechanism:** Four related defects in monthly usage reconciliation:
  1. **Short retention wipes rollup (`C:M-7`, `A:M-3a`):** `main.py:171-175` purges old sessions right before `reconcile_org_usage()` (`:194`), which rewrites `org_usage_monthly` from remaining rows and zeroes orgs with none. When `0 < session_retention_days < elapsed days in month` (default 90 is unaffected), current-month usage is erased and tenants can exceed `maxMonthlySessions`/`maxMonthlyMinutes`.
  2. **Reconcile may never run (`C:L-4`, `A:M-3b`):** `main.py:439-454` skips starting `retention_task` when all five retention settings are `0`, and any exception in earlier purge steps (`:156-190`) aborts before `:194`, breaking the documented 1-hour healing bound.
  3. **Lost concurrent increments (`C:L-3`):** `reconcile_org_usage` runs without `SELECT ... FOR UPDATE` on this month's rollup rows, overwriting concurrent `_bump_org_usage` commits between `:2388` and `:2423`.
  4. **Bulk upsert parameter limit (`A:M-3c`):** `db.py:2403-2423` upserts all orgs in one statement (5 bind params/org), exceeding `asyncpg`'s 32,767 limit past 6,553 orgs.
- **Fix:** Run `reconcile_org_usage` in its own leader-locked loop; skip or only raise (never lower) counts when the retention cutoff is after month start; lock current-month rollup rows (`SELECT ... FOR UPDATE`) before aggregating; and chunk bulk upserts (e.g., 1,000 orgs/batch).

#### M-5. `org_quota.py` `EXPIREAT` unconditionally shrinks org-wide reservation key TTL
- **Sources:** **A:M-1** — *gap in **SPEC-4** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/org_quota.py:22-37, 81-86`
- **Mechanism:** `_RESERVE_LUA` (`:35`) and `ensure_seeded` (`:86`) run unconditional `EXPIREAT`. A short-duration session (`maxDurationSeconds=60`) shrinks the shared `voiceplane:org-active-sessions:{ns}` expiry set by a 4-hour session to ~120s, dropping in-flight reservations early and forcing repeated DB re-seeds.
- **Fix:** Use `EXPIREAT ... GT` (or compare current `PTTL`/`TTL` in Lua) so expiry is only extended, never shortened.

#### M-6. `_enforce_org_session_quotas` queries active sessions from DB on every start
- **Sources:** **A:M-2** — *gap in **SPEC-4** / **DB-1** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/routes/public.py:406-420`, `packages/gateway/voiceplane_gateway/org_quota.py:81-83`
- **Mechanism:** When `max_concurrent_sessions` is configured and `usage.activeSessions > 0`, `routes/public.py:409-413` unconditionally calls `ctx.sessions.list_sessions(status="active", ...)` *before* `ensure_seeded` checks `await redis.exists(key)`, wasting a DB query on every session start after the first.
- **Fix:** Check `await redis.exists(key)` before querying active sessions from the database.

#### M-7. Stale `resource_version` mutated onto `body` causes K8s `422` on `404` fallback to `create`
- **Sources:** **A:M-5**
- **Where:** `packages/gateway/voiceplane_gateway/k8s_client.py:407-460, 737-784, 809-856`
- **Mechanism:** `upsert_agent_code_configmap`, `upsert_secret_set`, and `upsert_image_pull_secret` construct `body`/`secret_body` once outside their retry loop, mutate `body.metadata.resource_version = existing.metadata.resource_version` (`:443, :767, :837`), and fall through to `create_namespaced_*` on a `404`. Kubernetes rejects `create` with a populated `resourceVersion` as HTTP `422`. (`upsert_secret_set:758` also retains merged keys from the deleted Secret on fallback.)
- **Fix:** Build a fresh `V1ConfigMap`/`V1Secret` inside each loop iteration (or reset `resource_version = None` and rebuild data before `create`).

#### M-8. `create_project` leaks K8s namespace on duplicate name & `get_project_by_org` can crash with `MultipleResultsFound`
- **Sources:** **A:M-6**
- **Where:** `packages/gateway/voiceplane_gateway/routes/projects_webhooks.py:124-182`, `packages/gateway/voiceplane_gateway/db.py:1370-1380, 1409-1416, 3322-3323`
- **Mechanism:** `create_project` checks only `is_registered_namespace(req.namespace)`, never duplicate `req.name` (`unique=True`), and provisions the K8s namespace/RBAC/quotas before inserting into DB without catching `IntegrityError`—leaking the K8s namespace and returning HTTP 500. In addition, `get_project_by_org` queries `(name == org) | (namespace == org)` with `scalar_one_or_none()`, crashing with `MultipleResultsFound` if one org's `name` equals another org's `namespace`.
- **Fix:** Check both `name` and `namespace` before K8s provisioning, catch `IntegrityError -> 409` (cleaning up any newly created namespace), and resolve `get_project_by_org` deterministically (`namespace` first, then `name`).

#### M-9. `upload_session_recording` acquires the 8-slot upload semaphore before authenticating the request
- **Sources:** **A:M-7** — *gap in **GW-3** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/routes/internal.py:69-113, 178-222`
- **Mechanism:** `upload_session_recording` acquires `_recording_upload_slots()` (8 slots) at `:199` before `_store_recording` calls `_authenticate_internal_session_callback` at `:220`. *(Nuance: auth still validates `X-Voiceplane-Callback-Token` before reading the request body, preventing slow-loris body-streaming holds, but unauthenticated requests to `/internal` still consume semaphore slots during the DB lookup and queue ahead of legitimate runners.)*
- **Fix:** Authenticate the session and `X-Voiceplane-Callback-Token` before acquiring `_recording_upload_slots()`.

#### M-10. LiveKit SIP webhook: dial-out/warm-transfer participants can trigger a duplicate bot, and inbound SIP omits `maxDurationSeconds`
- **Sources:** **A:M-8**, **C:L-6** — *gap in **SEC-1** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/routes/public.py:741, 947-992, 1041-1108, 1240-1259, 1418-1439, 1780-1809`, `transports/livekit.py:266-271, 417-446, 593-596`, `main.py:278-283`
- **Mechanism:**
  1. **Duplicate bot dispatch (`C:L-6`, `A:M-8`):** Dial-out and warm-transfer SIP participants carry no `sip.ruleID`, so the webhook falls back to same-tenant `roomPrefix` matching (`:971-992`). Gateway-created rooms hold `livekit_room_lock_key` (not `livekit_sip_dispatched_key`), while the webhook only checks `livekit_sip_dispatched_key` (`:1098-1108`). A matching rule claims a second pod and joins a second bot into the active call.
  2. **Missing `maxDurationSeconds` (`A:M-8`):** Inbound SIP sessions (`:1247-1258`) omit `"maxDurationSeconds"` from `SessionRow.metadata`, causing the reaper (`main.py:278-283`) to fall back to the 4-hour hard cap (`14400s`) instead of `spec.session.maxDurationSeconds`.
- **Fix:** Require `sip.ruleID` for inbound SIP dispatch (ignoring dial-out/transfer SIP participants) and check `livekit_room_lock_key`; record `"maxDurationSeconds"` in inbound SIP session metadata.

#### M-11. `/ws/session/{session_id}` leaks active sessions on pod WebSocket connect failure
- **Sources:** **A:M-9** — *gap in **POD-8** (11-27)*
- **Where:** `packages/gateway/voiceplane_gateway/routes/public.py:2173-2178` (compare `:2287-2329`)
- **Mechanism:** `websocket_session_proxy` calls `proxy_websocket_to_pod` directly instead of `_proxy_and_finish_on_connect_failure` (used by `/ws/{provider}`), so a pod connect failure skips `finish_session` and leaks the active session/quota until timeout or reaper.
- **Fix:** Route `/ws/session/{session_id}` through `_proxy_and_finish_on_connect_failure`.

---

### Operator, Runner & CLI

#### M-12. Canary pods are never replaced when a setting inherited from the stable spec changes
- **Sources:** **C:M-8** *(reproduced)* — *gap in **POD-9** (11-27)*
- **Where:** `packages/common/voiceplane_common/crd.py:177-200, 263-278` (`build_canary_pod_spec`), `packages/operator/voiceplane_operator/reconciler.py:185-191, 249`, `packages/gateway/voiceplane_gateway/k8s_client.py:1463-1470, 1496-1499`
- **Mechanism:** Canary pods inherit `secretDigests`, `rolloutNonce`, `transports` (including transport `secretRef`s), `nodeSelector`, `tolerations`, `serviceAccountName`, `observability`, `reusePolicy`, and `drainGracePeriodSeconds` from the stable `VoiceAgentSpec`, yet `reconciler.py:185-191` labels canary pods with the static `spec.canary.revision` string. Rotating a Secret (even one referenced only by `spec.canary.secretRefs`) or restarting an agent rolls stable pods while leaving canary pods on revoked keys or stale settings.
- **Fix:** Compute the canary pod revision label from `spec.canary.revision` combined with a hash of `build_canary_pod_spec(spec)`.

#### M-13. Operator-deleted `DRAINING` pods with live calls stop counting against `maxAgents`, and their drain runs twice
- **Sources:** **C:M-9** *(planner step reproduced; rest verified from code)*
- **Where:** `packages/operator/voiceplane_operator/reconciler.py:203-205, 232-246`, `packages/operator/voiceplane_operator/main.py:650-657, 701-708`, `packages/operator/voiceplane_operator/pod_builder.py:163-166, 302`, `packages/runner/voiceplane_runner/cli.py:52-56, 76, 97-112`
- **Mechanism:** After `drainGracePeriodSeconds` expires on an old-revision `DRAINING` pod, the operator deletes it:
  1. `pod_builder.py` sets both `terminationGracePeriodSeconds` and `VOICEPLANE_DRAIN_GRACE_SECONDS` to `drainGracePeriodSeconds`. On kubelet's SIGTERM, the runner treats it as a fresh drain and lets the live call run for a *second* full grace window (when `drainGracePeriodSeconds < maxDurationSeconds`).
  2. As soon as the pod is deleting, both `reconciler.py:203-205` and `main.py:653-656` exclude it from `occupied` and `live_active_or_draining`, causing the operator to spawn a replacement pod and `reconcile_active_set` to evict it from Redis—letting the gateway admit more live sessions than `maxAgents`.
- **Fix:** Keep deleting `ACTIVE`/`DRAINING` pods counted in `occupied` and in the Redis active set until gone; on operator deletion after drain expiry, stop the call (e.g., `/stop` first or distinct drain behavior) instead of running a second drain grace period.

#### M-14. `HostNetworkPolicySync.sync_once` race, non-tenant flapping, stale `_tenant_applied`, and unbounded `_ns_locks`
- **Sources:** **C:L-2** *(reproduced)*, **A:M-10** — *gaps in **HN-1** / **HN-2** (11-27)*
- **Where:** `packages/operator/voiceplane_operator/host_network.py:276-279, 346-357, 451-544`, `packages/operator/voiceplane_operator/main.py:744, 1096-1103`
- **Mechanism:**
  1. **Race (`C:L-2`, `A:M-10`):** `sync_once` lists `desired` namespaces (`:451`) *before* `existing` policies (`:452`), so a policy written concurrently by `ensure_tenant_namespace` for a newly created tenant namespace appears in `existing - desired` (`:497`) and is deleted immediately, cutting off LiveKit/SIP egress for ~15s.
  2. **Non-tenant flapping (`C:L-2`, `A:M-10`):** `ensure_tenant_namespace` writes `HOST_NETWORK_TENANT_POLICY` unconditionally (even in namespaces without `voiceplane.io/tenant=true`), while `sync_once` deletes it every 15s.
  3. **Stale failover cache (`A:M-10`):** `_on_leadership_change` (`main.py:1096-1103`) never clears `_host_network._tenant_applied` (or `cidrs`), so a re-elected leader can skip re-applying a drifted policy until the next `sync_once`.
  4. **Unbounded `_ns_locks` (`A:M-10`):** `self._ns_locks.setdefault(namespace, asyncio.Lock())` (`:517`) is never pruned when namespaces are removed.
- **Fix:** List `existing` policies *before* `desired` namespaces; align `ensure_tenant_namespace` and `sync_once` on which namespaces own the policy; clear `_tenant_applied` on leadership gain; and prune `_ns_locks` for deleted namespaces.

#### M-15. `OverflowError` in `_update_crash_backoff` after 1,024 crashes
- **Sources:** **A:M-11** *(reproduced in `.venv`)* — *gap in **OPR-5** (11-27)*
- **Where:** `packages/operator/voiceplane_operator/main.py:485-494`
- **Mechanism:** `crash_backoff_base_seconds * (2 ** (failures - 1))` evaluates `float * int` before `min(...)`. At `failures == 1025` (`2 ** 1024`), converting to IEEE-754 float raises unhandled `OverflowError`, failing every subsequent reconcile pass for that agent until restart or revision change.
- **Fix:** Cap the exponent before exponentiation: `2 ** min(failures - 1, 30)`.

#### M-16. `on_agent_deleted` races in-flight `_run_reconcile`
- **Sources:** **A:M-12**
- **Where:** `packages/operator/voiceplane_operator/main.py:582-583, 619, 640, 710, 856-859, 1039-1056, 1290-1347`
- **Mechanism:** `on_agent_deleted` (`:1337-1347`) runs `_forget_agent` and `_redis_sync.cleanup_agent` without acquiring `_agent_lock(namespace, name)`. If `_run_reconcile` is mid-pass, `_forget_agent` skips removing `_reconcile_locks[key]` (leaking it permanently), and the resuming reconcile re-writes TTL-less Redis keys and Prometheus `POOL_GAUGE` series after deletion.
- **Fix:** Acquire `_agent_lock(namespace, name)` in `on_agent_deleted` (and check a deleted marker / re-check CR existence before final writes in `_run_reconcile`), then drop the lock entry after release.

#### M-17. `@kopf.timer` still attaches Kopf finalizers from standby replicas
- **Sources:** **A:M-13** *(verified against `.venv` `kopf==1.45.2`)* — *gap in **RES-6** (11-27)*
- **Where:** `packages/operator/voiceplane_operator/main.py:1231, 1307-1311, 1355-1368`, `charts/voiceplane/templates/rbac.yaml:121-122`
- **Mechanism:** With `settings.peering.standalone = True` (`:1231`), every replica runs Kopf's handler pipeline independently. `kopf.timer` hardcodes `requires_finalizer=True`, so both leader and standby replicas patch `kopf.zalando.org/KopfFinalizerMarker` onto every `VoiceAgent` CR (racing each other on add/remove) and stranding CRs in `Terminating` if the operator is scaled to 0 or uninstalled.
- **Fix:** Replace `@kopf.timer` with a single leader-only periodic `asyncio` task (and remove Kopf finalizers from CRs on cleanup/migration).

#### M-18. Operator never prunes ghost warm pods from Redis `warm_pool_key`
- **Sources:** **A:M-14** — *gap in **POD-4** / **OPR-2** (11-27)*
- **Where:** `packages/operator/voiceplane_operator/main.py:633-648`, `packages/operator/voiceplane_operator/reconciler.py:202-274`, `packages/gateway/voiceplane_gateway/pool_manager.py:41, 138-178`
- **Mechanism:** `main.py:633-648` only reads `warm_pool_members` when `pods_to_sync_warm_redis` is non-empty and only *adds* missing live warm pods; it never diffs and removes `members - live_warm_pods`. Pods deleted out-of-band linger in `warm_pool_key` until Gateway `/start` pops them, incurs K8s 404s, and hits `_MAX_GHOST_SKIPS` (3), forcing unnecessary cold starts.
- **Fix:** Diff `warm_pool_members` against live warm pods on reconcile and call `remove_warm_pod` for stale members.

#### M-19. Unsynchronized cross-thread access to `SessionAudioRecorder._pcm`
- **Sources:** **A:M-15**
- **Where:** `packages/runner/voiceplane_runner/recording.py:128, 147-235`, `packages/runner/voiceplane_runner/timeline.py:430-446`, `packages/runner/voiceplane_runner/server.py:943, 957`
- **Mechanism:** `SessionAudioRecorder` has no `threading.Lock`, yet `timeline.py:430-446` calls `asyncio.to_thread(recorder.append_frame, ...)` for non-16kHz/mono frames (e.g., bot TTS) while invoking `append_frame` directly on the event-loop thread for 16kHz mono frames (e.g., user mic). At teardown, `server.py:943` runs `to_wav_bytes()` in a worker thread while `finally:` (`:957`) calls `recorder._pcm.clear()` on the event-loop thread.
- **Fix:** Guard `append_frame`, `to_wav_bytes`, and `clear` with a `threading.Lock()`.

#### M-20. CLI insecure-HTTP warning skipped on `auth login` and direct `httpx` calls; `auth use-token/use-key --verify` overwrites config before verifying
- **Sources:** **A:M-16**
- **Where:** `packages/cli/voiceplane_cli/main.py:395, 439-441, 476, 624, 649-665, 736, 1438`
- **Mechanism:**
  1. `_api` (`:439-441`) warns on plain HTTP only when `Authorization` is present, so `auth login` (`:624`) sends plaintext passwords over HTTP without warning. Direct `httpx` calls at `:476`, `:736`, and `:1438` also bypass `_warn_if_insecure_remote_http`.
  2. `_save_credential_cmd` (`:649-665`, used by `auth use-token --verify` and `auth use-key --verify`) saves the candidate credential *before* calling `/auth/me`, clobbering existing working credentials on failure—and when `VOICEPLANE_PRIVATE_API_KEY` is set in the environment (`:395`), `--verify` checks the env var instead of the candidate token.
- **Fix:** Warn on all credentialed HTTP requests (including `/auth/login` and direct `httpx` calls), and verify the candidate token via an explicit `Authorization` header *before* calling `save_cli_config`.

---

### Helm Chart, Docker, CI & Scripts

#### M-21. `gateway.metricsPort` and `operator.metricsPort` hardcoded to `9090` in NetworkPolicies
- **Sources:** **A:M-17**
- **Where:** `charts/voiceplane/templates/networkpolicy.yaml:293, 316`
- **Mechanism:** NetworkPolicies hardcode `port: 9090` instead of templating `.Values.gateway.metricsPort` and `.Values.operator.metricsPort`, silently blocking scraping when custom metrics ports are configured.
- **Fix:** Template both ports from `.Values.{gateway,operator}.metricsPort`.

#### M-22. Gateway `checksum/secrets` misses `postgresql.auth.postgresPassword` when `username: "postgres"` and omits recording storage `existingSecret`s
- **Sources:** **A:M-18**
- **Where:** `charts/voiceplane/templates/gateway.yaml:85-105` (compare `_helpers.tpl:513`, `_gateway_env.tpl:273-290`, `gateway.yaml:163, 184-192`)
- **Mechanism:** `gateway.yaml:97` checks `ne $pgAuth.username ""` instead of `or (not $user) (eq $user "postgres")`, missing `postgresPassword` when `username: "postgres"`. The checksum block also omits S3/GCS recording storage `existingSecret`s, so rotating those credentials does not roll gateway pods.
- **Fix:** Align `gateway.yaml:97` with `voiceplane.pgPasswordKey` and include recording storage `existingSecret`s in `checksum/secrets`.

#### M-23. Unreachable host-network notes in `NOTES.txt` when `networkPolicy.enabled=false`
- **Sources:** **A:M-19**
- **Where:** `charts/voiceplane/templates/NOTES.txt:43-91`
- **Mechanism:** `{{- if .Values.networkPolicy.enabled }}` remains open through line 91, making the `networkPolicy is off` warnings at lines 73–86 unreachable dead code.
- **Fix:** Close `{{- end }}` after line 53.

#### M-24. `voiceplane.valkeyPodPort` ignores `valkey.haproxy.service.port` in NetworkPolicies
- **Sources:** **A:M-20**
- **Where:** `charts/voiceplane/templates/_helpers.tpl:422-433`, `charts/voiceplane/templates/networkpolicy.yaml:201` (and `_helpers.tpl:1341, 1409`)
- **Mechanism:** `voiceplane.valkeyPodPort` always returns `valkey.service.port`, ignoring `valkey.haproxy.service.port` even though HAProxy listens on `.Values.haproxy.service.port` (`valkey-1.0.0.tgz` `haproxy-deployment.yaml:93`).
- **Fix:** Return `valkey.haproxy.service.port` (or allow both ports) when Valkey HAProxy is enabled.

#### M-25. Same-namespace NetworkPolicy selectors omit `app.kubernetes.io/instance`
- **Sources:** **A:M-21**
- **Where:** `charts/voiceplane/templates/networkpolicy.yaml:262-266`, `charts/voiceplane/templates/networkpolicy-components.yaml:98-102`
- **Mechanism:** Selectors for `dashboard`/`gateway`/`helm-test` and `livekit-sip`/`coturn` omit `app.kubernetes.io/instance: {{ .Release.Name }}`, allowing cross-release traffic when multiple Voiceplane releases share a namespace.
- **Fix:** Add `app.kubernetes.io/instance: {{ .Release.Name }}` to match `networkpolicy.yaml:174-180`.

#### M-26. Unpinned Dockerfile base image digests & `release.yml` `+build` SemVer tag bug
- **Sources:** **A:M-22**
- **Where:** `deploy/docker/python.Dockerfile:9, 11, 50`, `dashboard/Dockerfile:2, 11`, `.github/workflows/release.yml:49-53`
- **Mechanism:** Base `FROM`/`COPY --from` images lack `@sha256:...` digest pins (reproducibility & supply-chain drift). In `release.yml:49-53`, the SemVer regex permits `(\+[0-9A-Za-z.-]+)?` (`+` is invalid in OCI tags), and an invalid manual `workflow_dispatch` `inputs.version` silently falls back to `0.1.0-${GITHUB_SHA::7}` instead of failing.
- **Fix:** Pin all `FROM`/`COPY --from` references by `@sha256:...`; drop `(\+[0-9A-Za-z.-]+)?` from `release.yml`'s regex and fail fast on invalid manual version input.

#### M-27. `deploy/kind/enterprise/test-deps.yaml` hardcodes `voiceplane/gateway:dev` & broken `kubectl` JSONPath in `docs/deployment.md`
- **Sources:** **A:M-23**
- **Where:** `deploy/kind/enterprise/test-deps.yaml:430, 583`, `deploy/kind/scripts/kind-e2e-enterprise.sh:71`, `docs/deployment.md:267`
- **Mechanism:** `test-deps.yaml` hardcodes `voiceplane/gateway:dev` (ignoring `IMAGE_TAG` in `kind-e2e-enterprise.sh`), and `docs/deployment.md:267` uses `{.items[*].endpoints[*].addresses[*]}` on a single named `EndpointSlice` (which returns empty) while omitting the `default/kubernetes` Service ClusterIP.
- **Fix:** Substitute `IMAGE_TAG` in `kind-e2e-enterprise.sh`; remove `.items[*]` from the `kubectl get endpointslice` command in `docs/deployment.md:267` and include the `default/kubernetes` Service IP.

---

### React Dashboard

#### M-28. Keyset session pagination falsely trips legacy `limit`-fallback mode (and `useSessionList.ts` re-enables `hasMore` every 4s at 50 sessions)
- **Sources:** **A:H-17**, **C:L-9** *(reproduced)*, **A:M-24** (bullet 2) — *regression in **UI-4** (11-27)*
- **Where:** `dashboard/src/pages/sessionList.ts:12-20, 80-91`, `dashboard/src/pages/useSessionList.ts:119, 128-140, 186-204`, `packages/gateway/voiceplane_gateway/routes/private.py:1036-1047`, `packages/gateway/voiceplane_gateway/db.py:151-156`
- **Mechanism:** `sessionCursor()` truncates microseconds to milliseconds while the gateway widens `before` by `+999µs`, so for 99.9% of rows (`000..998µs`) the cursor row itself is echoed on the next page (yielding 49 fresh rows/page). At exact page boundaries (50, 99, 148, ... sessions), `before=` returns `[lastRow]`, tripping `cursorWasIgnored()` (`page.every(seenIds.has)`), permanently switching to legacy `limit` mode, displaying `"(this gateway does not support paging cursors)"`, capping history at 1,000 rows, and re-fetching up to 1,000 rows every 4s. Compounded by `useSessionList.ts:136-138`, which resets `hasMore=true` every 4s at exactly 50 sessions, and uncoordinated `loadHead`/`loadMore` races on `limit`-mode switch.
- **Fix:** Adopt the opaque `X-Next-Cursor` header (exact microsecond cursor, no `+999µs` widening), or ignore the cursor row itself in `cursorWasIgnored()`; stop re-enabling `hasMore` when the end was already reached and abort/serialize `loadHead` vs `loadMore`.

#### M-29. `Webhooks.tsx` always displays a red error toast `"Delivery retry failed"` on every successful retry
- **Sources:** **A:H-19** — *regression from `ee13383` (**ERR-7**)*
- **Where:** `dashboard/src/pages/Webhooks.tsx:155-175` vs `packages/gateway/voiceplane_gateway/routes/projects_webhooks.py:391-430`
- **Mechanism:** Commit `ee13383` changed manual delivery retry to async durable re-queuing (returning HTTP 200 with `success: false` until the worker delivers it). `Webhooks.tsx:160-164` still branches on `if (updated.success)` and therefore displays `toast.error("Delivery retry failed", ...)` on every queued retry.
- **Fix:** Show `toast.info("Delivery retry queued", ...)` when retry returns HTTP 200 with `success: false`.

#### M-30. `Sip.tsx` breaks SIP Dispatch Rules for `operator` users
- **Sources:** **A:H-20**
- **Where:** `dashboard/src/pages/Sip.tsx:172-197, 302-312, 688-725, 1159-1194`, `dashboard/src/auth/permissions.ts:35`, `packages/gateway/voiceplane_gateway/routes/private.py:1525-1526, 1791-1796`
- **Mechanism:** Gateway requires `admin` for trunks and `operator` for dispatch rules. `Sip.tsx` fetches trunks and dispatch rules in a single `Promise.all` whenever `canOperate` is true; for `operator` users, the trunk `403`s reject `Promise.all`, discard dispatch rules, show an error banner, and disable all creation buttons. *(Verified coupling nuance: `routes/private.py:1791-1796` also requires tenant-scoped `operator`s to pass non-empty `trunkIds` when creating a dispatch rule, while `Sip.tsx:1159-1194` only allows choosing from `sipTrunks` with no manual input.)*
- **Fix:** Split trunk (`canAdmin`) vs dispatch-rule (`canOperate`) fetches/controls, and either allow `operator` read-only access to `GET /v1/sip/trunks` (scoped) or add a manual `trunkIds` input in the dispatch-rule modal.

#### M-31. Additional dashboard correctness, CSP, RBAC, and bundle issues
- **Sources:** **A:M-24** (remaining 7 bullets)
- **Items:**
  1. **Login 403 flash + double fetch** (`dashboard/src/App.tsx:340-343`): Clears `showLogin` before `await checkAuth()`, firing `useClusterData` before `syncAllowedNamespace(me)` and while `authMe` is still `null`.
  2. **Unauthorized `default` org card** (`dashboard/src/pages/Organizations.tsx:249-343`, `App.tsx:567-573`): Renders the built-in `default` org card and `"Switch Org"` button even when `!canUseDefaultNs`.
  3. **`viewer` audio 403 / corrupted download** (`dashboard/src/components/SessionTimelineDrawer.tsx:599-630`): Renders `<audio>` player and `.wav` download link for `viewer` role (auto-403 on open; downloads 403 JSON as `.wav`).
  4. **CSP blocks `blob:` `AudioWorklet`** (`dashboard/security-headers.conf.template:9` vs `dashboard/src/pages/Playground.tsx:166-197, 765-791`): `script-src 'self'` blocks `AudioWorklet.addModule(blobUrl)`, silently falling back to deprecated `ScriptProcessorNode`. Serve the worklet as a static same-origin asset.
  5. **Unchecked `dailyRoom` link** (`dashboard/src/pages/Playground.tsx:2270`): Renders `<a href={session.dailyRoom}>` without the `isSafeExternalUrl` check used at `:2205`.
  6. **Stuck refresh spinners** (`dashboard/src/pages/AuditLogs.tsx:51-75`, `PodLogDrawer.tsx:55-81`, `SessionTimelineDrawer.tsx:120-151`): Manual/non-silent loads superseded by a silent/debounced load leave `refreshing`/`loading` stuck *(remaining gap of Partial **UI-5** in `review-findings-2026-11-27.md`)*.
  7. **Monolithic 1.22 MB bundle** (`dashboard/src/App.tsx:14-25`, `vite.config.ts:5-18`): Eager static imports of all 12 pages (including `Playground.tsx` / `livekit-client`, ~612 KB). Add `React.lazy()` + `manualChunks`.

---

## 4. Low Severity & Housekeeping

### Gateway
- **L-1. Webhook attempt can outlive its lease** (**C:L-5** — `db.py:1807-1808, 1825-1842`, `webhooks.py:228-241`): `lease_until` is computed from the Python clock *before* DB pool checkout (up to 30s wait), while `_execute_claimed_delivery` budgets `lease - 5.0` from *after* claim returns. Pool wait > 5s lets another replica re-claim and duplicate-send the HTTP webhook (`lease_token` still fences DB writes). Compute `lease_until` in SQL (`now() + interval`) and derive the attempt budget from it.
- **L-2. Drain doesn't count telephony WebSockets still waiting for a pod** (**C:L-7** — `transports/websocket.py:406-423`, `routes/public.py:2212-2293`): `ACTIVE_PROXIED_WEBSOCKETS` is incremented only inside `proxy_websocket_to_pod`, so an accepted carrier WebSocket waiting through handshake or cold start counts as `0` during drain. Increment at `accept()`.
- **L-3. `scale_agent` does not call `invalidate_agent_cache`** (**A:L-1** — `k8s_client.py:353-368`, `routes/private.py:839`): Leaves `get_agent_cached` stale for up to 2s after scaling.
- **L-4. `_parse_session_cursor` raises unhandled HTTP 500 on huge ints or Unicode digits** (**A:L-2** — `routes/private.py:1036-1047`): `ms_raw.isdigit()` accepts `"²:abc"` (`ValueError`) and huge integers (`OSError`/`OverflowError`). Validate ASCII digits and catch conversion errors as HTTP 400.
- **L-5. `resolve_agent_daily_provisioner` uses uncached `get_agent` and falls back to platform `ctx.daily` on K8s error** (**A:L-3** — `transports/daily.py:115-145`): Daily counterpart of **SEC-4** (fixed for LiveKit in `transports/livekit.py:551-560`, missed for Daily). Use `get_agent_cached` and raise 503 on error.
- **L-6. Wildcard SCIM tokens list `system_admin` accounts that `_scim_target_error` refuses to read or modify** (**A:L-4** — `routes/scim.py:149-161, 588-606`): Filter out `system_admin` from `list_users` for wildcard SCIM tokens too.
- **L-7. Out-of-cap `ev.seq` in a mixed event batch pushes `next_free` past `cap` and drops valid `ev.seq=None` events** (**A:L-5** — `db.py:2677-2687`): Clamp/exclude `ev.seq >= cap` when computing `next_free`.
- **L-8. `_ns_subset_clause` nests `func.replace` per namespace and hits SQLite's 1,000-depth limit at ~997 namespaces** (**A:L-6** — `db.py:168-187`): Fails with `OperationalError: Expression tree is too large` on SQLite (deferred join table tracked in **DB-6**).

### Operator, CRD, Runner, CLI & Examples
- **L-9. Capped pod-creation passes over-report `status.counts.pending` / `POOL_GAUGE`** (**A:L-7** — `operator/main.py:815-822, 850-859`): Checks `created_count < len(manifests)` (post-slice) instead of `created_count < total_planned_creates`, over-reporting `pending`/`total` by `total_planned_creates - cap`.
- **L-10. Leadership lapses without a catch-up pass** (**C:L-1** *(reproduced)* — `operator/leader.py:51-53, 104-126, 186-207`): `is_leader` flips `False` on local monotonic expiry and `True` again on a later renew while `_reported_leader` stayed `True`, so `_notify` never calls `_on_change(True)` and pod/demand events dropped during the lapse wait up to 60s for the timer. Call `_on_change(True)` when `try_acquire_or_renew` succeeds with `was_leader == False`.
- **L-11. Smaller operator and CRD edge cases** (**C:L-11**):
  - **Early standby takeover** (`operator/leader.py:130, 179-183`): `_observed_at_monotonic` is recorded *before* `read_namespaced_lease` (up to 5s RPC latency shaved off standby wait).
  - **ExternalIP-only nodes** (`operator/host_network.py:57, 116-118`): `NODE_ADDRESS_TYPES` includes only `InternalIP`, producing no host CIDRs for ExternalIP-only nodes.
  - **`minAgents` without `maxAgents`** (`charts/voiceplane/crds/voiceagent-crd.yaml:118-128`): CRD CEL rule requires both fields present, so `minAgents: 20` alone passes API admission and is then Rejected by the operator (Pydantic defaults `maxAgents=10`).
  - **`canary.revision` format** (`voiceagent-crd.yaml:180-183`, `common/crd.py:180`, `pod_builder.py:48, 333`): Missing DNS/K8s-label regex pattern allows values like `v2_beta` or uppercase that then fail every pod create with HTTP 422.
- **L-12. Large tool results drop timeline events** (**C:L-8** *(reproduced)* — `runner/timeline.py:68-85, 245-258`, `common/models.py:183-190`): `_safe_json_value` bounds per-string length (2048) and item count (32) with no total serialized size cap; payloads >16 KB fail `SessionEventInput._bound_payload` with `ValidationError`, dropping `tool.completed` and leaving the tool stuck `in_progress`. Cap total serialized payload size.
- **L-13. CLI secret input edge cases** (**A:L-8** — `cli/main.py:537-541, 1529-1543, 1599-1602`): `secrets set --from-file` raises unhandled `FileNotFoundError`; combining `--file -` with a single positional `KEY` double-reads exhausted stdin and stores `""`; `secrets image-pull-secret --password-stdin` accepts empty passwords.
- **L-14. `examples/livekit-agent/bot.py` casts `holdSeconds` with raw `float(...)`** (**A:L-9** — `examples/livekit-agent/bot.py:213-215, 293, 537`): Use `_safe_hold_seconds(...)` (already used at `:924, :983`) to avoid crashes on non-numeric/null input and enforce `[1.0, 14400.0]` clamping.

### Helm, Scripts, Nginx & Docs
- **L-15. `platform.mirrorRegistry` validation omits `valkey.haproxy.image.registry` and `valkey.metrics.exporter.image.registry`** (**A:L-10** — `charts/voiceplane/templates/_validate_subcharts.tpl:45-49`).
- **L-16. `voiceplane.gatewayMigrationsJob` renders on `helm template --is-upgrade` contrary to comments/docs** (**A:L-11** — `_helpers.tpl:1512-1528`, `values.yaml:219-220`, `docs/deployment.md:157`).
- **L-17. `.dockerignore` omissions and misleading `dashboard/.dockerignore`** (**A:L-12**): Root `.dockerignore` does not exclude `recordings/`, `charts/`, `docs/`, or `dashboard/e2e/`; `dashboard/.dockerignore` is unused because `dashboard/Dockerfile` must build from the repo root.
- **L-18. `Makefile` gaps** (**A:L-13**): `Makefile:28` omits `--ignore-scripts` in `dashboard-build`, and `Makefile:106` omits `CLUSTER_NAME=$(CLUSTER_NAME)` in `kind-e2e-ui`.
- **L-19. `dashboard/nginx.conf.template` body-size limit and duplicate security headers** (**A:L-14** — `dashboard/nginx.conf.template:6-64`): Leaves Nginx's default `1m` `client_max_body_size` (vs 10 MiB in `routes/public.py:2087`) and appends duplicate `CSP`/`X-Content-Type-Options` headers on `/v1/` without `proxy_hide_header`.
- **L-20. Minor doc, script, and prior-report drift** (**A:L-15**, **C:§4**):
  - `docs/deployment.md:133` says `livekitSip.enabled` (actual key is `sip.enabled`).
  - `docs/deployment.md:391` external Secret checksum note is stale for `helm upgrade` with cluster access (still true for out-of-band rotations / offline renders).
  - `charts/voiceplane/README.md:343` says gateway-provisioned tenant namespaces always get the PDB (now honors `pdb.activeAgents.enabled`).
  - `scripts/gen_values_schema.py:6` references non-existent `tests/unit/test_chart_schema.py`.
  - `deploy/kind/scripts/kind-e2e-enterprise.sh:79-86` uses fixed `/tmp/vp-pf-*.log` paths.
  - `docs/review-findings-2026-11-27.md:14, 37` still describes fixes as uncommitted on `operator-node-address-discovery`, and `OPS-4` says `"Fixed"` instead of `"Done"`.

### Dashboard & Process Hygiene
- **L-21. Minor dashboard cleanups** (**A:L-16**):
  - `Playground.tsx:1696-1740`: Genesys AudioHook close/DTMF frames hardcode `id: "pg-genesys"` and static `seq: 99`/`2`.
  - `Playground.tsx:1653-1659`: `handleSwitchMicDevice` only updates `livekit`.
  - `AgentRevisionsDrawer.tsx:139-143, 575-596`: `newCodeError` is never cleared on edit or template load, blocking `applyCanary`.
  - `Sessions.tsx:149-179`: Analytics `useEffect` ignores `refreshSeq` and refetches unfiltered `/v1/sessions/analytics` on client filter changes.
  - `Organizations.tsx:94-112, 310-325, 426-441`: `load()` lacks a race/abort guard, and quota cards omit `Monthly sessions`.
  - `Toast.tsx:50-156`: Leaks timeout timers on unmount.
  - `ApiKeys.tsx:334-335`: Interpolates `?namespace=*` for wildcard keys.
- **L-22. Lint, formatting, test warning, and E2E coverage hygiene** (**A:L-17**, **C:§4**):
  - 22 `oxlint` `set-state-in-effect` warnings in `dashboard/src/` (`App.tsx`, `Playground.tsx`, `Sip.tsx`, `PodLogDrawer.tsx`, `SessionTimelineDrawer.tsx`, etc.).
  - `ruff format --check packages tests` flags 40 files; CI does not enforce formatting.
  - 120 pytest deprecation warnings (`aiosqlite` Python 3.12 datetime adapter + `PipelineTask`/`PipelineRunner` in `tests/unit/test_review_fixes_runner.py:378-392`).
  - `kind` E2E runs only on release tags and manual triggers; upgrade and rollback paths (**H-2**, **H-3**, **M-3**) are not tested on PRs or nightly runs.

---

## 5. Previously Tracked Open/Deferred Items (Not Repeated Above)

Still tracked in `docs/review-findings-2026-11-27.md` (**C:§3**):
- **Deferred parts of Partial rows:** HA Valkey, separate LiveKit Redis, Cluster-safe keys (**RES-4**); PgBouncer and external HA Postgres requirement (**RES-5**); operator namespace scoping (**OPR-1**); `Idempotency-Key` on dial-out/start (**ERR-2**); pagination for `/v1/agents`, `/v1/pods`, `/v1/secrets` (**DB-8**); audit-log/table partitioning (**DB-4**); `user_namespaces` join table (**DB-6**); S3 `DeleteObjects` batching (**ERR-6**); streaming/presigned recording uploads (**GW-3**); informers/SSE for the dashboard (**UI-1**).
- **Unfixed Low items:** ~40 Low items from `docs/review-findings-2026-11-27.md` (`SEC-5`–`SEC-11`, `POD-14`–`POD-16`, `ERR-9`–`ERR-12`, `UI-7`–`UI-10`, `OPS-12`–`OPS-15`, `RUN-2`–`RUN-8`, etc.).

---

## 6. Recommended Fix Order

1. **Unblock CI & releases immediately:** **CI-1** (`oxlint`) and **CI-2** (dashboard Trivy CVEs), plus **H-14** and **H-15** before cutting any `v*` release.
2. **Fix cross-tenant security exposures:** **CRIT-1** (empty-scope users/API keys) and **H-1** (SCIM tokens on project delete).
3. **Fix upgrade, rollback & drain reliability:** **H-2**, **H-3**, **H-4**, **H-5**, **M-1**, and **M-3** (all touch rollout/migration/drain safety).
4. **Fix live-call & pool/runner corruption:** **H-6**, **H-7**, **H-8**, **H-9**, **H-10**, and **M-2** (plus **M-10**, **M-11**, **M-12**, **M-13**, **M-19**).
5. **Fix broken user-facing dashboard & CLI flows:** **H-11** (`--bot-file` 422), **H-17** (`bot.py` placeholder overwrite), **H-18** (`Secrets.tsx` clobber), **H-19** (cross-org stale UI + `Playground` staleness), then **M-28**–**M-31**.
6. **Fix chart & production-deploy blockers:** **H-12** (Valkey Sentinel digest), **H-13** (`global.imagePullSecrets`), **H-16** (`docs/deployment.md`), then **M-21**–**M-27**.
7. **Fix quota, rollup & operator hardening:** **M-4**–**M-9**, **M-14**–**M-18**, **M-20**, followed by **L-1**–**L-22**.
