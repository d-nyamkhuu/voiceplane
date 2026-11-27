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

### `RunnerArguments` Compatibility & Auto-Instrumentation
All argument classes in `voiceplane_runner.types` inherit directly from `pipecat.runner.types.*` (passing strict `isinstance()` checks against native `pipecat-ai` types) while adding Voiceplane helpers:
- `args.session_id`, `args.agent_name`, `args.pod_name`, `args.body` (custom JSON payload from `/start` or `/dialout`)
- `args.cancel_event` (`asyncio.Event` triggered on `/stop` or drain timeout)
- **Auto-attached `SessionTimelineObserver`:** `voiceplane-runner` automatically attaches a `SessionTimelineObserver` to `PipelineTask` runs so turn boundaries, barge-in interruptions, DTMF events, tool-call durations, and TTFB/TTFA metrics stream to the Call Session Viewer with zero boilerplate (you can also instantiate it explicitly via `args.create_timeline_observer()`). Transcript text and tool arguments/results remain redacted unless `spec.observability.captureTranscripts` / `captureToolPayloads` are enabled.
- **Transport-agnostic `autoRecord`:** When `spec.observability.autoRecord: true` (or `recordSession: true` on `/start` or `/dialout`), `voiceplane-runner` captures mixed caller + bot WAV audio directly from the pipeline across **all** transports and uploads it to the Gateway for playback at `/v1/sessions/{session_id}/recording/audio`.
- **Typed Subclasses:**
  - `LiveKitRunnerArguments` (`url`, `token`, `room_name`)
  - `DailyRunnerArguments` (`room_url`, `token`)
  - `WebSocketRunnerArguments` (`websocket`, `transport_type`, `call_data: CallData | None` containing `call_id`, `stream_id`, `from_number`, `to_number`, and `custom_parameters`)
  - `SmallWebRTCRunnerArguments` (`webrtc_connection`, `ice_servers`)
  - `SIPRunnerArguments` (`user`, `domain`, `password`, `transport`, `dialout_uri`)
  - `MOQRunnerArguments` (`relay_url`, `namespace`, `participant_id`, `peer_id`, `verify_ssl`, `serve`)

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
- The Gateway provisions an isolated, tenant-prefixed LiveKit room (`<namespace>_<room>`) and returns `livekitUrl`, `livekitToken` (for the client), and `roomName`, while handing the bot pod a separate internal URL (`VOICEPLANE_LIVEKIT_INTERNAL_URL`) and bot JWT.
- Supports bundled LiveKit (the `livekit-server` dependency chart, with single-port `7882/UDP` mux), inbound/outbound SIP trunking (`sip.enabled: true` + `/internal/livekit/webhook` / `/v1/public/webhooks/livekit`), cold/warm call transfers, and opt-in S3/GCS Egress recording (`egress.enabled: true`).

### 2. Generic WebSockets
- Start a session with `{"transport": "websocket"}` to receive a one-time signed `wsUrl` (`/ws/session/{session_id}?token=...`) and `sessionToken`.
- Tokens are single-use (replay-protected in Redis via `voiceplane:wstoken:{jti}`).

### 3. Telephony Media Streams (All 7 Pipecat Serializers)
Supports all 7 Pipecat telephony Media Streams providers out of the box (and can be tested live with browser microphone μ-law/PCM capture in the **Voice Playground → PSTN** tab):

| Provider | Pipecat Serializer | Webhook Format | Wire Audio Framing |
|---|---|---|---|
| `twilio` | `TwilioFrameSerializer` | TwiML XML (`<Connect><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `telnyx` | `TelnyxFrameSerializer` | TeXML (`<Connect><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `plivo` | `PlivoFrameSerializer` | Plivo XML (`<Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `exotel` | `ExotelFrameSerializer` | Exotel Stream XML (`<Response><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `vonage` | `VonageFrameSerializer` | NCCO JSON (`connect` WebSocket) | Binary 16kHz L16 PCM |
| `jambonz` | `JambonzFrameSerializer` | `listen` JSON verb | Binary 8kHz L16 PCM |
| `genesys` | `GenesysAudioHookSerializer` | AudioHook v2 JSON + binary | Binary 8kHz G.711 PCMU |

- **Inbound webhook XML/JSON generators:**
  - `POST /v1/public/{agent}/telephony/{provider}/webhook?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>`
  - `POST /v1/public/webhooks/{org}/{agent}/{provider}?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` (embeds `_pipecatCloudServiceHost` for carrier compatibility)
- **Media Streams WebSocket ingress:** `/ws/{provider}` (e.g., `/ws/twilio`, `/ws/telnyx`).
- Authenticate the inbound webhook with `?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` or native Twilio request validation (`VOICEPLANE_TWILIO_AUTH_TOKEN` / `X-Twilio-Signature`).
- The WebSocket itself is authenticated by the single-use, agent-bound telephony token that the webhook response embeds (in the stream URL and, in case the carrier drops the `<Stream url>` query string, as a `<Parameter name="token">`). `?token=` on `/ws/{provider}` accepts only that token; the static telephony secret or a public API key must be sent as `Authorization: Bearer ...`, and private (`sk_`) keys are refused. A Twilio signature does not replace the token. Query-string tokens are redacted from uvicorn logs.

### 4. SmallWebRTC / Generic WebRTC (WHIP)
- Start with `{"transport": "smallwebrtc"}` (aliases `"webrtc"` and `"whip"` are accepted).
- The Gateway returns client ICE/TURN servers (supporting static STUN, dynamic `iceCredentialsUrl`, or ephemeral `coturn` REST credentials) and proxies SDP offers via `/v1/public/{agent}/sessions/{session_id}/api/offer` (JSON) or `/api/whip` (RFC 9725 raw SDP).

### 5. Direct SIP (`SIPTransport` / baresip)
- Configure `transports.sip` (`domain`, `user`, `transport: udp|tcp|tls`, `secretRef`).
- Per-session SIP dial-out overrides from public callers are blocked by default (`allowSessionOverrides: false`) to prevent toll fraud.

### 6. Daily & Media over QUIC (MOQ)
- **Daily:** Configure `VOICEPLANE_DAILY_API_KEY` (or per-agent `transports.daily.secretRef`) and call `/start` with `createDailyRoom: true` to receive `dailyRoom` and `dailyToken`.
- **MOQ:** Configure `VOICEPLANE_MOQ_RELAY_URL` / `transports.moq.relayUrl` for WebTransport relay sessions (public caller relay overrides disabled by default via `allowSessionOverrides: false`).
