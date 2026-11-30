# Monitoring and tuning

- **Metrics Ports:** Gateway and Operator expose Prometheus `/metrics` on dedicated unrouted port `9090` (never exposed through Nginx/HTTPRoute).
- **Key Metrics:**
    - `voiceplane_operator_pool_pods{namespace, agent, state}`
    - `voiceplane_gateway_sessions_started_total{agent, transport, claim_type}`
    - `voiceplane_gateway_sessions_completed_total{agent, status}`
    - `voiceplane_gateway_sessions_active{agent}`
    - `voiceplane_gateway_rejected_429_total{agent}`
    - `voiceplane_gateway_pod_claim_seconds`
- **Built-In `PrometheusRule` Alerts:** `VoiceplanePoolSaturated429`, `VoiceplaneWarmPoolDepleted`, `VoiceplaneHighSessionErrorRate`, and `VoiceplaneSlowColdStart` (p95 cold-start pod claim over 10 s: calls are waiting on pod creation).
- **Pod churn:** with the default `reusePolicy: Never`, every call deletes its agent pod and creates a new one. Scheduler, CNI, kubelet, quota admission and registry latency then cap the call rate. For trusted single-tenant agents, use `spec.scaling.reusePolicy: Cooldown`, which returns the pod to the warm pool. Keep `minAgents` above the expected burst, and watch `VoiceplaneSlowColdStart`.
- **Registry on the pod-start path:** `agents.forceImagePullAlways` (default true) makes every agent pod start check the registry, so a registry outage stops warm-pool refills. Put a pull-through mirror in the cluster or region (`platform.mirrorRegistry`). Only on trusted single-tenant clusters, pin agent images by digest and set it false (`IfNotPresent`); a cached image then runs without a pull-credential re-check.
- **Tenant quotas:** `tenantDefaults.resourceQuota` applies per tenant namespace and is shared by all its agents. Size `pods`, `requests.cpu` and `requests.memory` together for the sum of the agents' `maxAgents` plus their warm pools. With the default `agent-1x` profile (`500m` CPU / `1Gi` RAM request), `32` CPUs / `64Gi` fit **64** default agent pods whatever `pods` says (the `LimitRange` `250m` / `512Mi` defaultRequest only fills in containers that omit explicit requests). An agent that reaches the quota shows `Degraded`.
- **Custom runner ports & legacy Ingress:** If any `VoiceAgent` sets `spec.runnerPort` to a port other than `8080`, add it to `networkPolicy.extraRunnerPorts` so the tenant isolation policy permits Gateway ingress to that port. On clusters without Gateway API CRDs, enable `gateway.ingress.enabled: true` (routes `/v1`, `/auth`, `/scim`, `/ws`, `/healthz`, and `/` to Dashboard; never `/internal` or `/metrics`).
- **Extensible AI provider catalog:** Add custom or on-prem AI provider presets at runtime without rebuilding the Gateway via Helm `gateway.extraProviders` or env vars `VOICEPLANE_EXTRA_PROVIDERS_JSON` / `VOICEPLANE_EXTRA_PROVIDERS_FILE`.
- **Credential rotation:** Valkey and livekit-server read their credentials only at start-up, so the chart puts a digest of them on their pods and `helm upgrade` restarts them when one changes (a short Redis outage for the standalone Valkey). The first upgrade to this chart version restarts both once. See the [chart README](https://github.com/d-nyamkhuu/voiceplane/blob/main/charts/voiceplane/README.md#rotating-credentials).
- **Grafana Dashboard:** Automatically provisioned as a ConfigMap (`grafana_dashboard: "1"`) when `observability.grafanaDashboard.enabled: true`.
- **OpenTelemetry:** Set `observability.defaultOtlpEndpoint` to inject `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME=voiceplane-<agent>` into agent pods.

## Data Retention, Session Reaper & Operator Tuning

Configure via `gateway.extraEnv` / `operator.extraEnv` as needed (setting a retention period or reaper interval to `0` disables that sweep):

| Component | Environment Variable | Default | Purpose |
|---|---|---|---|
| Gateway | `VOICEPLANE_SESSION_EVENT_RETENTION_DAYS` | `30` | Purges call timeline events **and** stored WAV recordings older than N days. |
| Gateway | `VOICEPLANE_WEBHOOK_DELIVERY_RETENTION_DAYS` | `30` | Purges historical webhook delivery rows. |
| Gateway | `VOICEPLANE_SESSION_RETENTION_DAYS` | `90` | Purges completed session metadata records. |
| Gateway | `VOICEPLANE_AUDIT_LOG_RETENTION_DAYS` | `365` | Purges audit trail rows older than N days (`0` = keep forever). |
| Gateway | `VOICEPLANE_AGENT_REVISION_RETENTION_COUNT` | `50` | Keeps the latest N deployment revisions per agent. |
| Gateway | `VOICEPLANE_RETENTION_DELETE_BATCH_SIZE` | `10000` | Rows deleted per batch commit during retention cleanup. |
| Gateway | `VOICEPLANE_SESSION_REAPER_INTERVAL_SECONDS` | `60` | Interval for reaping orphaned/crashed `active` sessions. |
| Gateway | `VOICEPLANE_SESSION_REAPER_GRACE_SECONDS` | `90` | Grace window before marking an orphaned session timed out. |
| Gateway | `VOICEPLANE_WEBHOOK_MAX_ATTEMPTS` | `5` | Maximum durable delivery attempts (`2s, 10s, 30s, 120s` backoff). |
| Gateway | `VOICEPLANE_MAX_COLD_START_WAITERS` | `500` | Cap on concurrent cold-start waiters (excess returns `503` + `Retry-After: 5`). |
| Gateway | `VOICEPLANE_ENABLE_DOCS` | unset | Overrides OpenAPI `/docs` & `/openapi.json` (`true` / `false`; default off in `auth.mode=enforced`). |
| Operator | `VOICEPLANE_RECONCILE_WORKERS` | `16` | Concurrent agent reconciliation workers. |
| Operator | `VOICEPLANE_RECONCILE_INTERVAL_SECONDS` | `60` | Periodic reconciliation resync interval. |
| Operator | `VOICEPLANE_MAX_POD_CREATES_PER_PASS` | `50` | Max new agent pods created per reconcile pass. |
| Operator | `VOICEPLANE_POD_CREATE_CONCURRENCY` | `10` | Parallel Kubernetes pod-create API calls. |
| Operator | `VOICEPLANE_CRASH_BACKOFF_BASE_SECONDS` / `MAX_SECONDS` | `10` / `300` | Exponential backoff when an agent revision crash-loops. |
| Operator | `VOICEPLANE_REQUIRE_NETWORK_POLICY` | `true` | Refuse creating agent pods in a namespace missing `voiceplane-agents-isolation`. |
