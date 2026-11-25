# CLI Reference (`voiceplane`)

The `voiceplane` CLI manages agents, deployments, secrets, sessions, projects, API keys, webhooks, and audit logs directly against the native Voiceplane Gateway API (`/v1/*` and `/auth/*`).

## Installation

```bash
# From the repository root (editable workspace install via uv)
make install

# Verify
.venv/bin/voiceplane --help
```

## Global Options & Output Formats

Every command supports global flags placed **before** the subcommand:

```bash
voiceplane [--gateway-url URL] [-o | --output rich|plain|json] <command> ...
```

| Flag | Env Var | Default | Description |
|---|---|---|---|
| `--gateway-url` | `VOICEPLANE_URL` | `http://localhost:8000` | Base URL of the Voiceplane Gateway. |
| `-o`, `--output` | `VOICEPLANE_OUTPUT` | `rich` | `rich` (formatted tables), `plain` (tab-separated, no ANSI), or `json` (machine-readable stdout). |

### Configuration Precedence & Local Context File

Voiceplane stores user credentials and context in `~/.config/voiceplane/config.toml` (or `$XDG_CONFIG_HOME/voiceplane/config.toml`, overridable via `VOICEPLANE_CONFIG`) with strict **`0600`** permissions.

Resolution order (highest priority first):
1. CLI flags (`--gateway-url`, `-n`/`--namespace`)
2. Environment variables (`VOICEPLANE_URL`, `VOICEPLANE_NAMESPACE`, `VOICEPLANE_PRIVATE_API_KEY`, `VOICEPLANE_PUBLIC_API_KEY`)
3. Saved `~/.config/voiceplane/config.toml`
4. Built-in defaults (`http://localhost:8000`, `voiceplane-agents`)

### Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success |
| `1` | API error (`4xx`/`5xx`), network failure, or runtime error |
| `2` | Invalid arguments, missing required flags, or invalid `voiceplane.toml` |

---

## `voiceplane.toml` Reference

Scaffold a starter file with `voiceplane init`:

```toml
agent_name = "my-voice-agent"
image = "ghcr.io/your-org/my-voice-agent:1.0.0"
bot_file = "bot.py"                 # Optional: mount local bot.py via ConfigMap (no Docker build needed)
agent_profile = "agent-1x"          # agent-1x | agent-2x | agent-3x | agent-gpu-small
image_pull_policy = "Always"        # Optional: Always | IfNotPresent | Never
secret_sets = ["ai-provider-keys"]  # List of K8s Secret names (single string also accepted)
image_pull_secrets = ["ghcr-creds"] # List of dockerconfigjson Secret names

[scaling]
min_agents = 1                      # Pre-warmed idle pods (0 = scale to zero)
max_agents = 10                     # Hard concurrency cap (returns HTTP 429 above cap)
cooldown_seconds = 300              # Retention window when reuse_policy = "Cooldown"
reuse_policy = "Never"              # Never (fresh pod per call) | Cooldown
cold_start_timeout_seconds = 60     # Max wait for a cold-start pod

[session]
max_session_duration = 3600         # Hard upper call duration (seconds)
idle_timeout_seconds = 300          # Pipeline inactivity timeout (seconds)
drain_grace_period_seconds = 3600   # Max grace period for draining pods on rolling update

[transports]
default = "livekit"                 # livekit | daily | websocket | smallwebrtc | sip | moq

[env]
LOG_LEVEL = "INFO"
```

---

## Command Reference

### Authentication (`auth`)

```bash
# Interactive local login (saves session token to ~/.config/voiceplane/config.toml with 0600 perms)
voiceplane --gateway-url https://voiceplane.example.com auth login --email admin@example.com

# Non-interactive login from stdin (never puts secrets in argv or shell history)
printf '%s\n' "$PASSWORD" | voiceplane auth login --email admin@example.com --password-stdin

# Save an existing bearer token or private API key
printf '%s\n' "$SK_KEY" | voiceplane auth use-token --stdin --verify

# Save a public API key (used automatically by `voiceplane agent start`)
printf '%s\n' "$PK_KEY" | voiceplane auth use-key --public --stdin

# Show authenticated identity, role, allowed namespaces, and active context
voiceplane auth whoami

# Revoke active session server-side and clear saved local token (--all also clears public key)
voiceplane auth logout
```

### Multi-Tenant Projects (`projects`)

```bash
# List accessible projects (* marks your active default namespace)
voiceplane projects list

# Provision an isolated tenant namespace (Namespace + RBAC + NetworkPolicy + ResourceQuota)
voiceplane projects create sales -n team-sales --description "Sales voice agents"

# Persist active default namespace in ~/.config/voiceplane/config.toml
voiceplane projects select team-sales

# Clear saved default namespace (reverts to voiceplane-agents)
voiceplane projects select --clear

# Delete a project registration (revokes scoped keys and tenant grants)
voiceplane projects delete <project-id>
```

### Local Development (`dev`) & Deploying (`init`, `deploy`)

```bash
# Run a bot locally with hot-reload & local WebRTC/WebSocket runner (no Docker or K8s needed)
voiceplane dev examples/livekit-agent/bot.py --port 8080

# Generate voiceplane.toml interactively or with flags
voiceplane init --name support-bot --image ghcr.io/acme/support-bot:1.0.0

# Deploy from voiceplane.toml in the current directory (automatically uploads bot_file if set)
voiceplane deploy

# Deploy with CLI overrides (including --bot-file for zero-Docker inline bot.py rollouts)
voiceplane deploy -f voiceplane.toml \
  --bot-file ./bot.py \
  --min-agents 2 --max-agents 20 \
  --profile agent-2x \
  --secrets ai-keys --secrets crm-keys \
  --note "Release v1.1.0" \
  -n team-sales

# Force deploy without confirmation (records a forced-deploy revision note)
voiceplane deploy --force

# Render the VoiceAgent Kubernetes CRD YAML without applying
voiceplane deploy --dry-run
```

### Agents (`agent`)

```bash
# List deployed VoiceAgents and pool counts
voiceplane agent list [-n <namespace>]

# Inspect phase, statusMessage, revision, pod pool counts, scaling, and canary state
voiceplane agent status <agent-name> [-n <namespace>]

# Trigger a zero-downtime warm-pool rolling restart while active calls drain
voiceplane agent restart <agent-name> [-n <namespace>]

# View immutable deployment revision history
voiceplane agent revisions <agent-name> [--limit 20] [-n <namespace>]

# Configure, stage, promote, or abort a weighted canary rollout
voiceplane agent canary <agent-name> --weight 10 --bot-file ./bot_v2.py --note "Canary v2"
voiceplane agent canary <agent-name> --weight 25 --revision <rev>
voiceplane agent canary <agent-name> --promote
voiceplane agent canary <agent-name> --abort

# Roll back an agent to a previous revision hash
voiceplane agent rollback <agent-name> --revision <rev> [--note "Revert regression"]

# Live-scale warm buffer and max concurrency (does not roll active pods)
voiceplane agent scale <agent-name> --min-agents 2 --max-agents 25

# Start an on-demand session via POST /v1/public/{agent}/start
voiceplane agent start <agent-name> --transport livekit --body '{"language":"en"}'

# Stream logs by pod name, --pod, or auto-selected active/warm pod via --agent
voiceplane agent logs <pod-name> --tail 200 --follow
voiceplane agent logs --agent <agent-name> --tail 100 -f

# Delete a VoiceAgent and its managed code ConfigMaps & revision history
voiceplane agent delete <agent-name>
```

### Secrets (`secrets`)

For security, secret values are never accepted as positional `KEY=VALUE` arguments on the command line (avoiding shell history and process-list leaks).

```bash
# List Secret sets and key names (values are never returned)
voiceplane secrets list [-n <namespace>]

# Prompt securely for one or more keys
voiceplane secrets set ai-keys OPENAI_API_KEY DEEPGRAM_API_KEY

# Pipe a single key value on stdin
printf '%s' "$OPENAI_API_KEY" | voiceplane secrets set ai-keys OPENAI_API_KEY

# Load KEY=VALUE pairs from a .env file (or `-` to read .env lines from stdin)
voiceplane secrets set ai-keys --file .env
cat .env | voiceplane secrets set ai-keys --file -

# Load individual keys from files
voiceplane secrets set ai-keys --from-file GOOGLE_APPLICATION_CREDENTIALS=./sa.json

# Remove a single key from a Secret set
voiceplane secrets unset ai-keys DEEPGRAM_API_KEY

# Delete an entire Secret set
voiceplane secrets delete ai-keys

# Create or update a dockerconfigjson image pull secret
printf '%s\n' "$GHCR_TOKEN" | voiceplane secrets image-pull-secret ghcr-creds \
  --server ghcr.io --username my-user --password-stdin
```

### Sessions (`sessions`)

```bash
# List active and historical sessions
voiceplane sessions list [--agent <name>] [--status active|completed|error|cancelled] [--limit 100]

# Inspect a single session record
voiceplane sessions get <session-id>

# Inspect a session with call timeline summary and events
voiceplane sessions get <session-id> --timeline

# Place an outbound PSTN/SIP call handled by an agent
voiceplane sessions dialout <agent-name> --to +15551234567 [--from +15559876543] [--provider livekit_sip|twilio|telnyx|sip]

# Cold or warm transfer a live session to another phone number or SIP URI
voiceplane sessions transfer <session-id> --to +15557654321 [--mode cold|warm] [--dialtone]

# Gracefully terminate an active session
voiceplane sessions stop <session-id>
```

### API Keys, Webhooks, Audit Logs & Analytics

```bash
# API keys (scoped by default to your active namespace; pass '*' explicitly for all namespaces)
voiceplane keys list
voiceplane keys create prod-caller --type public --role operator --namespaces team-sales --expires-days 90
voiceplane keys revoke <key-id>

# Signed outbound webhooks
voiceplane webhooks list
voiceplane webhooks create ops-alerts --url https://hooks.example.com/voiceplane
voiceplane webhooks test <webhook-id>

# Immutable audit logs (requires system_admin)
voiceplane audit list --action agent.upsert --limit 50

# Session latency (TTFB/TTFA) and token usage rollups
voiceplane analytics [-n <namespace>]
```

### Scripting / CI Example (`-o json`)

```bash
# Trigger a deploy and extract the resulting revision hash in CI
REV=$(voiceplane -o json deploy -f voiceplane.toml --force | jq -r '.revision')
voiceplane -o json agent status my-voice-agent | jq '{phase, revision, counts}'
```
