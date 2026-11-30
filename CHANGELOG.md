# Changelog

All notable changes to Voiceplane are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). While the version is `0.x`, minor releases may
contain breaking changes; they are called out under **Breaking**.

The Python packages, the Helm chart (`version` and `appVersion`) and the images share one
version. A `v*` tag publishes all of them (see `.github/workflows/release.yml`), and the
release refuses to start if any checked-in version disagrees with the tag.

## [0.2.0] - Unreleased

First public release.

### Breaking

- **Helm chart layout:** infrastructure moved onto the official dependency charts. Valkey replaces
  the bundled Redis (`valkey.*`), and LiveKit and Egress come from the LiveKit charts
  (`livekit-server.*`, `egress.*`). A vendored PostgreSQL subchart is available
  (`postgresql.enabled`). The `global.*` settings other than `imagePullSecrets` moved to
  `platform.*`. The render fails on every old key and names its replacement; see
  [Upgrading from chart 0.1.x](charts/voiceplane/README.md#upgrading-from-chart-01x).
- **Outbound dialing:** `POST /v1/public/{agent}/dialout` no longer accepts public (`pk_`) API
  keys. Use a private (`sk_`) key or a signed-in operator.
- **Public routes:** `viewer` principals are refused on all `/v1/public/*` session routes: start,
  dialout, transfer, the session proxy and inbound telephony. Public keys may transfer only to
  `spec.transports.transferAllowlist` targets.
- **Twilio dialout:** the platform's `VOICEPLANE_TWILIO_AUTH_TOKEN` is no longer used as a
  fallback. Each tenant secret needs its own `TWILIO_AUTH_TOKEN`.
- **API keys:** revoking a private (`sk_`) key now requires `admin`, the same role that creating
  one requires.
- **Python:** 3.12 or newer is required.

### Added

- Warm-pool state lives in pod labels, claimed with conditional pod patches; the pool no longer
  keeps state in Redis.
- The operator discovers host-network node addresses for SIP and LiveKit
  (`networkPolicy.hostNetworkDiscovery`), so `hostNetworkCidrs` is no longer required.
- Support for an external Redis, PostgreSQL over TLS, S3/GCS recording storage with workload
  identity, and per-component credential Secrets.
- Database migrations run in a pre-upgrade hook Job.
- GKE and EKS end-to-end runners (`make gke-e2e`, `make eks-e2e`) and a Playwright UI suite for
  the dashboard.
- Install from a published release: signed images under `ghcr.io/d-nyamkhuu/voiceplane/*` and
  the OCI chart `oci://ghcr.io/d-nyamkhuu/charts/voiceplane`.

### Security

- The gateway no longer reads pods cluster-wide. Its warm-pool cache watches the agents namespace
  and each `voiceplane.io/tenant=true` namespace through its per-namespace Role, following
  organizations as they are created and deleted.
- The gateway claims only pods whose ownerReference names the agent's `VoiceAgent` by uid, as
  the operator does, so a look-alike pod in a tenant namespace can never be handed call
  credentials.
- The dashboard's nginx keeps the gateway's sandbox Content-Security-Policy on bot-proxy and
  recording responses.

### Fixed

- The stale-session reaper releases the pod it found, not the pod named in the session record,
  and frees a second pod still labelled with a running call.
- Session lookups no longer switch to a second pod that carries the same session label.
- Cold-start waiters on an agent with a canary follow canary and stable changes made during the
  wait, instead of timing out with a 504.
- A call past `maxDurationSeconds` ends through the runner's own timeout, with its final timeline
  flush and recording, before the gateway reaper and then the operator's pod watchdog step in.
- Each multi-method public route has its own OpenAPI operation ID.

## 0.1.x

Pre-release builds used before the first public release; they were not published.
