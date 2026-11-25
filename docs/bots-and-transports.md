# Writing Bots & Configuring Transports

Voiceplane runs standard [Pipecat](https://github.com/pipecat-ai/pipecat) Python bots inside pre-warmed Kubernetes pods via **`voiceplane-runner`**, and exposes a Pipecat client-compatible `/v1/public/*` data plane across six real-time transports.

---

## Authoring a Bot for `voiceplane-runner`

A Voiceplane bot module exposes an async `bot(args)` function and optional `prewarm()` and `register_routes(app)` hooks.

```python
import logging
from voiceplane_runner import LiveKitRunnerArguments, RunnerArguments

logger = logging.getLogger("my-bot")
_VAD = None

async def prewarm() -> None:
    """Runs once at pod boot BEFORE Kubernetes marks the pod Ready (WARM)."""
    global _VAD
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    _VAD = SileroVADAnalyzer()

async def bot(args: RunnerArguments) -> None:
    """Runs once per claimed voice session."""
    # Optional: attach Call Session Timeline observer for the Dashboard viewer
    timeline_observer = args.create_timeline_observer()

    if isinstance(args, LiveKitRunnerArguments):
        # args.url, args.token, args.room_name, args.body, args.session_id
        ...
```

### `RunnerArguments` Compatibility
All argument classes in `voiceplane_runner.types` inherit directly from `pipecat.runner.types.*` (passing strict `isinstance()` checks against native `pipecat-ai` types) while adding Voiceplane helpers:
- `args.session_id`, `args.agent_name`, `args.pod_name`, `args.body` (custom JSON payload from `/start`)
- `args.cancel_event` (`asyncio.Event` triggered on `/stop` or drain timeout)
- `args.create_timeline_observer()` — returns a Pipecat `BaseObserver` that batches turn, transcript, tool-call, barge-in, and TTFB/TTFA latency metrics to the Gateway.
- Subclasses: `LiveKitRunnerArguments`, `DailyRunnerArguments`, `WebSocketRunnerArguments`, `SmallWebRTCRunnerArguments`, `SIPRunnerArguments`, `MOQRunnerArguments`.

### Two Ways to Deploy Bot Code

1. **Custom Container Image (Recommended for Production):**
   Extend the `voiceplane/runner-base` image (see [`examples/livekit-agent/Dockerfile`](../examples/livekit-agent/Dockerfile)):
   ```dockerfile
   ARG RUNNER_BASE=ghcr.io/your-org/voiceplane/runner-base:0.1.0
   FROM ${RUNNER_BASE}
   COPY --chmod=0644 bot.py /app/bot.py
   USER 10001:10001
   ```
   Then deploy with `voiceplane deploy -f voiceplane.toml`.

2. **Inline `bot.py` Deployment (Rapid Prototyping / Dashboard Editor):**
   Submit `botCode` in `POST /v1/agents` (or use the Dashboard code editor). Voiceplane validates Python syntax (up to 256 KiB), mounts the file read-only at `/app/bot.py` via a garbage-collected ConfigMap (`voiceplane-code-<agent>`), uses `gateway.runnerImage` as the base image, and rolls pods cleanly whenever `codeSha256` changes.

---

## Connecting Clients (`/v1/public/{agent}/start`)

![Session Claim and Multi-Transport Handoff](assets/session-flow.svg)

Voiceplane preserves the Pipecat Client data-plane contract so `@pipecat-ai/client-js`, `pipecatcloud.Session`, and custom frontends work out of the box.

```bash
curl -X POST "https://voiceplane.example.com/v1/public/my-voice-agent/start" \
  -H "Authorization: Bearer pk_..." \
  -H "Content-Type: application/json" \
  -d '{
    "transport": "livekit",
    "createLiveKitRoom": true,
    "body": {"userId": "u-42", "language": "en"}
  }'
```

Key headers & options:
- **Namespace targeting:** Pass `?namespace=<ns>` or use the org-scoped endpoint `POST /v1/public/orgs/{org}/{agent}/start`. A public API key scoped to a single namespace auto-targets that namespace.
- **Canary override:** Send `X-Voiceplane-Canary: canary` or `stable` to force routing during QA.
- **Per-session HTTP proxy:** Any custom routes registered by `register_routes(app)` inside the bot pod are reachable via `/v1/public/{agent}/sessions/{session_id}/{path}` (internal control paths such as `/activate`, `/stop`, `/status`, and `/healthz` are blocked from public proxy access).

---

## Supported Transports

Test any transport live from the Dashboard's built-in **Voice Playground**:

![Voiceplane Voice Playground](assets/screenshots/voice-playground.png)

### 1. LiveKit (Default / First-Class)
- Set `transports.default: livekit` (and `createLiveKitRoom: true` in `/start`).
- The Gateway provisions an isolated, tenant-prefixed LiveKit room (`<namespace>_<room>`) and returns `livekitUrl`, `livekitToken` (for the client), and `livekitRoomName`, while handing the bot pod a separate internal URL (`VOICEPLANE_LIVEKIT_INTERNAL_URL`) and bot JWT.
- Supports bundled LiveKit (`livekit.enabled: true`), SIP trunking (`livekitSip.enabled: true`), and opt-in S3/GCS Egress recording (`livekitEgress.enabled: true`).

### 2. Generic WebSockets
- Start a session with `{"transport": "websocket"}` to receive a one-time signed `wsUrl` (`/ws/session/{session_id}?token=...`) and `sessionToken`.
- Tokens are single-use (replay-protected in Redis via `voiceplane:wstoken:{jti}`).

### 3. Telephony Media Streams (7 Carriers)
Supports **Twilio**, **Telnyx**, **Plivo**, **Exotel**, **Vonage**, **Jambonz**, and **Genesys**:
- **Inbound webhook XML/JSON generators:**
  - `POST /v1/public/{agent}/telephony/{provider}/webhook`
  - `POST /v1/public/webhooks/{org}/{agent}/{provider}` (embeds `_pipecatCloudServiceHost` for carrier compatibility)
- **Media Streams WebSocket ingress:** `/ws/{provider}` (e.g., `/ws/twilio`, `/ws/telnyx`).
- Authenticate carrier ingress with `VOICEPLANE_TELEPHONY_AUTH_SECRET` or native Twilio request validation (`VOICEPLANE_TWILIO_AUTH_TOKEN` / `X-Twilio-Signature`).

### 4. SmallWebRTC / Generic WebRTC (WHIP)
- Start with `{"transport": "smallwebrtc"}` (aliases `"webrtc"` and `"whip"` are accepted).
- The Gateway returns client ICE/TURN servers (supporting static STUN, dynamic `iceCredentialsUrl`, or ephemeral `coturn` REST credentials) and proxies SDP offers via `/v1/public/{agent}/sessions/{session_id}/api/offer` (JSON) or `/api/whip` (RFC 9725 raw SDP).

### 5. Direct SIP (`SIPTransport` / baresip)
- Configure `transports.sip` (`domain`, `user`, `transport: udp|tcp|tls`, `secretRef`).
- Per-session SIP dial-out overrides from public callers are blocked by default (`allowSessionOverrides: false`) to prevent toll fraud.

### 6. Daily & Media over QUIC (MOQ)
- **Daily:** Configure `VOICEPLANE_DAILY_API_KEY` (or per-agent `transports.daily.secretRef`) and call `/start` with `createDailyRoom: true` to receive `dailyRoom` and `dailyToken`.
- **MOQ:** Configure `VOICEPLANE_MOQ_RELAY_URL` / `transports.moq.relayUrl` for WebTransport relay sessions (public caller relay overrides disabled by default via `allowSessionOverrides: false`).
