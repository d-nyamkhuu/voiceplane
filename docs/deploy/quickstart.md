# Quickstart on kind

Run Voiceplane on a local [kind](https://kind.sigs.k8s.io/) cluster, built from source, and deploy the
reference LiveKit agent. Plan on about 15 minutes, most of it building images.

!!! note "Not for production"

    The kind setup turns off the checks that need a real registry (`platform.allowLocalDevImages`),
    keeps the database in SQLite and lets the chart generate every credential. Use
    [Production install](production.md) for a real cluster.

## Before you begin

Install:

- Docker
- [`kind`](https://kind.sigs.k8s.io/) v0.33.0 or newer (older releases may not enforce NetworkPolicy)
- `kubectl` and `helm` 3.14 or newer
- Python 3.12+ with [`uv`](https://docs.astral.sh/uv/)
- Node.js 22+, only if you rebuild or test the dashboard

## 1. Get the source

```bash
git clone https://github.com/d-nyamkhuu/voiceplane.git
cd voiceplane
```

## 2. Create the cluster

```bash
make install   # the Python workspace and the CLI (.venv/bin/voiceplane)
make kind-up   # kind cluster, images built and loaded, charts/voiceplane installed
```

## 3. Sign in

The chart generates the bootstrap admin password. Read it and sign the CLI in:

```bash
ADMIN_PASS=$(kubectl -n voiceplane-system get secret voiceplane-secrets \
  -o jsonpath='{.data.adminPassword}' | base64 -d)

printf '%s\n' "$ADMIN_PASS" | .venv/bin/voiceplane auth login \
  --email admin@voiceplane.local --password-stdin
```

The CLI keeps its session token in `~/.config/voiceplane/config.toml` (mode 0600).

## 4. Deploy an agent

Copy `.env.example` to `.env`, add your `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`, store them in the
cluster, and deploy the reference agent:

```bash
cp .env.example .env
.venv/bin/voiceplane secrets set ai-keys --file .env
.venv/bin/voiceplane deploy -f examples/livekit-agent/voiceplane.toml --secrets ai-keys
```

## 5. Check it works

```bash
.venv/bin/voiceplane agent status example-livekit-agent
```

Open <http://localhost:8000>, sign in as `admin@voiceplane.local`, and call the agent from the
**Voice Playground**.

!!! tip "Iterate without a cluster"

    `.venv/bin/voiceplane dev examples/livekit-agent/bot.py` runs and hot-reloads a `bot.py`
    locally with `voiceplane-runner`, with no Docker or Kubernetes.

## Optional: run the end-to-end suites

`make kind-e2e` checks the warm pool, LiveKit `/start`, the session proxy and zero-downtime
draining on this cluster.

`make kind-e2e-enterprise` is much heavier: it **upgrades the release in place** to a test
configuration (two gateway replicas on PostgreSQL, SIP, Egress, test-only secrets, Dex OIDC and
Keycloak SAML test identity providers), then runs the Playwright suite against every dashboard
page. It takes a long time and tens of GB of disk, so run it on a throwaway cluster.

```bash
make kind-e2e             # warm pool, LiveKit /start, proxy, zero-downtime drain
make kind-e2e-enterprise  # enterprise suite + Playwright UI suite (reconfigures the release)
make kind-e2e-ui          # rerun only the Playwright UI suite
```

## Clean up

```bash
make kind-down
```
