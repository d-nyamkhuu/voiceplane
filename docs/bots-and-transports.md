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
- **Runner SDK Helpers:**
    - `create_voiceplane_transport(args, transport_params=...)` (exported from `voiceplane_runner`): builds the right Pipecat transport across all 6 transports, including auto-configuring Vonage, Jambonz, and Genesys AudioHook WebSocket serializers.
    - `args.register_dtmf_handler(callback)` / `args.on_dtmf`: invokes your sync or async handler when the Gateway delivers digits via signed `POST /dtmf`.
    - `args.register_transfer_handler(callback)` / `args.on_transfer` and `args.register_transport(transport)`: handles signed `POST /transfer` call-transfer requests (custom callbacks run first; otherwise `voiceplane-runner` dispatches directly to the auto-captured Pipecat `SIPTransport`).
    - `get_current_runner_args()` (from `voiceplane_runner.types`): returns the active session's `RunnerArguments` from the current async context inside tool handlers or helper functions.
- **Auto-attached `SessionTimelineObserver`:** `voiceplane-runner` automatically attaches a `SessionTimelineObserver` to `PipelineWorker` (and its deprecated `PipelineTask` alias) runs so turn boundaries, barge-in interruptions, DTMF events, tool-call durations, and TTFB/TTFA metrics stream to the Call Session Viewer with zero boilerplate (you can also instantiate it explicitly via `args.create_timeline_observer()`). Transcript text and tool arguments/results remain redacted unless `spec.observability.captureTranscripts` / `captureToolPayloads` are enabled.
- **Transport-agnostic `autoRecord`:** When `spec.observability.autoRecord: true` (or `recordSession: true` on `/start` or `/dialout`), `voiceplane-runner` captures 16 kHz 16-bit mono mixed caller + bot WAV audio directly from the pipeline across **all** transports (capped at 20 MiB PCM / ~10.9 minutes per session; Gateway upload cap 25 MiB) and uploads it to the Gateway for playback at `/v1/sessions/{session_id}/recording/audio`.
- **Typed Subclasses:**
    - `LiveKitRunnerArguments` (`url`, `token`, `room_name`)
    - `DailyRunnerArguments` (`room_url`, `token`)
    - `WebSocketRunnerArguments` (`websocket`, `transport_type`, `call_data: CallData | None` containing `call_id`, `stream_id`, `from_number`, `to_number`, and `body`)
    - `SmallWebRTCRunnerArguments` (`webrtc_connection`, `ice_servers`)
    - `SIPRunnerArguments` (`user`, `domain`, `password`, `transport`, `dialout_uri`)
    - `MOQRunnerArguments` (`relay_url`, `namespace`, `participant_id`, `peer_id`, `verify_ssl`, `serve`)

### Local Dev Server (`voiceplane-runner` CLI) & Reserved Environment Variables
- Run `voiceplane dev bot.py` (which adds automatic `*.py` hot-reload) or invoke `voiceplane-runner` directly with `--bot <module:fn>`, `--host`, `--port` (default `8080`), `--reuse-policy Never|Cooldown`, and `--dev`.
- In `--dev` mode, the runner serves a built-in browser **Local Voice Playground** at `http://127.0.0.1:8080/dev` (backed by `/dev/start`, `/dev/stop`, `/dev/timeline`, and `/dev/recording`, plus standard `/healthz/live`, `/healthz/ready`, and `/status` probes). Cluster pods with `VOICEPLANE_RUNNER_COMMAND_KEY` set automatically ignore `--dev`.
- **Reserved `spec.env` names:** The operator reserves `POD_NAME`, `POD_NAMESPACE`, `POD_IP`, `RUNNER_PORT`, `RUNNER_HOST`, and any variable prefixed with `VOICEPLANE_`, `RUNNER_`, or `OTEL_` so tenant `spec.env` entries cannot alter pod identity, runner authentication, drain behavior, or OTLP configuration.

### Two Ways to Deploy Bot Code

1. **Custom Container Image (Recommended for Production):**
    Extend the `voiceplane/runner-base` image (see [`examples/livekit-agent/Dockerfile`](https://github.com/d-nyamkhuu/voiceplane/blob/main/examples/livekit-agent/Dockerfile)):
    ```dockerfile
    ARG RUNNER_BASE=ghcr.io/your-org/voiceplane/runner-base:0.2.0
    FROM ${RUNNER_BASE}
    COPY --chmod=0644 bot.py /app/bot.py
    USER 10001:10001
    ```
    Then deploy with `voiceplane deploy -f voiceplane.toml`.

2. **Inline `bot.py` Deployment (Rapid Prototyping / Dashboard Editor):**
    Submit `botCode` in `POST /v1/agents` (or use the Dashboard code editor, which includes built-in starter templates). Voiceplane validates Python syntax (up to 256 KiB), mounts the file read-only at `/app/bot.py` via a garbage-collected ConfigMap (`voiceplane-code-<agent>`), uses `gateway.runnerImage` as the base image, and rolls pods cleanly whenever `codeSha256` changes.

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

- **Namespace targeting:** Pass `?namespace=<ns>` (or `?org=<ns>`) or use the org-scoped endpoint `POST /v1/public/orgs/{org}/{agent}/start`. A public API key scoped to a single namespace auto-targets that namespace.
- **Canary override:** Send `X-Voiceplane-Canary: canary` or `stable` to force routing during QA.
- **Per-session HTTP proxy:** Any custom routes registered by `register_routes(app)` inside the bot pod are reachable via `/v1/public/{agent}/sessions/{session_id}/{path}` (internal control paths such as `/activate`, `/stop`, `/dtmf`, `/transfer`, `/status`, and `/healthz` are blocked from public proxy access).

---

## Supported Transports

Test any transport live from the Dashboard's built-in **Voice Playground**:

![Voiceplane Voice Playground](assets/screenshots/voice-playground.png)

### 1. LiveKit (Default / First-Class)
- Set `transports.default: livekit` (and `createLiveKitRoom: true` in `/start`). Per-agent overrides are supported via `spec.transports.livekit.{url, internalUrl, secretRef}`.
- The Gateway provisions an isolated, tenant-prefixed LiveKit room (`<namespace>_<room>`) and returns `livekitUrl`, `livekitToken` (for the client), and `roomName`, while handing the bot pod a separate internal URL (`VOICEPLANE_LIVEKIT_INTERNAL_URL`) and bot JWT.
- Supports bundled LiveKit (the `livekit-server` dependency chart, with single-port `7882/UDP` mux), inbound/outbound SIP trunking (`sip.enabled: true` + `/internal/livekit/webhook` / `/v1/public/webhooks/livekit`), cold/warm call transfers, and opt-in S3/GCS Egress recording (`egress.enabled: true`).

### 2. Generic WebSockets
- Start a session with `{"transport": "websocket"}` to receive a one-time signed `wsUrl` (`/ws/session/{session_id}?token=...`) and `sessionToken`.
- Tokens are single-use (replay-protected in Redis via `voiceplane:wstoken:{jti}`).
- [`examples/websocket-twilio-agent`](https://github.com/d-nyamkhuu/voiceplane/tree/main/examples/websocket-twilio-agent) is a minimal bot for checking this path and Twilio Media Streams without AI provider keys.

### 3. Telephony Media Streams (All 7 Pipecat Serializers)
Supports all 7 Pipecat telephony Media Streams providers out of the box (and can be tested live with browser microphone μ-law/PCM capture in the **Voice Playground → PSTN** tab). Restrict allowed carriers per agent via `spec.transports.websocket.telephonyProviders`:

| Provider | Pipecat Serializer | Webhook Format | Wire Audio Framing |
|---|---|---|---|
| `twilio` | `TwilioFrameSerializer` | TwiML XML (`<Connect><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `telnyx` | `TelnyxFrameSerializer` | TeXML (`<Connect><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `plivo` | `PlivoFrameSerializer` | Plivo XML (`<Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `exotel` | `ExotelFrameSerializer` | Exotel Stream XML (`<Response><Connect><Stream>`) | Base64 8kHz G.711 μ-law JSON |
| `vonage` | `VonageFrameSerializer` | NCCO JSON (`connect` WebSocket) | Binary 16kHz L16 PCM |
| `jambonz` | `JambonzFrameSerializer` | `listen` JSON verb | Binary 8kHz L16 PCM |
| `genesys` | `GenesysAudioHookSerializer` | AudioHook v2 JSON + binary | Binary 8kHz G.711 PCMU |

- **Inbound webhook XML/JSON generators:**
    - `POST /v1/public/{agent}/telephony/{provider}/webhook?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>`
    - `POST /v1/public/webhooks/{org}/{agent}/{provider}?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` (embeds `_pipecatCloudServiceHost` for carrier compatibility)
- **Media Streams WebSocket ingress:** `/ws/{provider}` (e.g., `/ws/twilio`, `/ws/telnyx`).
- Authenticate the inbound webhook with `?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>` or native Twilio request validation (`VOICEPLANE_TWILIO_AUTH_TOKEN` / `X-Twilio-Signature`). That platform token only verifies inbound signatures: outbound dialout always uses the tenant secret's own `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN`.
- The WebSocket itself is authenticated by the single-use, agent-bound telephony token that the webhook response embeds (in the stream URL for all carriers, plus a `<Parameter name="token">` fallback for Twilio, Telnyx, and Exotel in case the carrier drops the `<Stream url>` query string). `?token=` on `/ws/{provider}` accepts only that token; the static telephony secret or a public API key must be sent as `Authorization: Bearer ...`, and private (`sk_`) keys are refused. A Twilio signature does not replace the token. Query-string tokens are redacted from uvicorn logs.

#### Outbound Dialout Secret Keys
When triggering `POST /v1/agents/{name}/dialout`, `POST /v1/public/{agent}/dialout`, or `voiceplane sessions dialout`, attach a Secret via `spec.secretRefs` (or pass `secretRef` in the request) containing the keys for your chosen provider:

| Provider | Required Secret Keys | Optional Secret Keys |
|---|---|---|
| `livekit_sip` | *(None — uses namespace outbound SIP trunk or `sipTrunkId`)* | `LIVEKIT_SIP_OUTBOUND_TRUNK_ID` (or `SIP_OUTBOUND_TRUNK_ID`) |
| `twilio` | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER` (or `fromNumber` in request) | `TWILIO_API_BASE_URL` (SSRF-validated) |
| `telnyx` | `TELNYX_API_KEY`, `TELNYX_CONNECTION_ID` (or `sipTrunkId`), `TELNYX_FROM_NUMBER` (or `fromNumber`) | `TELNYX_API_BASE_URL` (SSRF-validated) |
| `sip` | Uses `spec.transports.sip` credentials (`secretRef`) | — |

### 4. SmallWebRTC / Generic WebRTC (WHIP)
- Start with `{"transport": "smallwebrtc"}` (aliases `"webrtc"` and `"whip"` are accepted).
- The Gateway returns client ICE/TURN servers and proxies SDP offers via `/v1/public/{agent}/sessions/{session_id}/api/offer` (JSON) or RFC 9725 WHIP endpoints (`POST /api/whip` raw SDP, `PATCH /api/whip/{pc_id}` trickle ICE with `application/trickle-ice-sdpfrag` + `If-Match`, and `DELETE /api/whip/{pc_id}`).
- **ICE / TURN configuration (`spec.transports.smallwebrtc`):** Supports static `iceServers` / `internalIceServers` (or per-session `iceServers`), bundled ephemeral `coturn` REST credentials, or dynamic TURN fetchers via `iceProvider` (`metered`, `cloudflare`, `xirsys`, `twilio`, `custom_url`), `iceCredentialsUrl`, and `secretRef`:
    - **Static Secret keys:** `WEBRTC_ICE_SERVERS_JSON`, `WEBRTC_INTERNAL_ICE_SERVERS_JSON`, `STUN_URLS`, `TURN_URLS`, `TURN_USERNAME`, `TURN_CREDENTIAL`.
    - **Dynamic provider Secret keys:** `WEBRTC_ICE_PROVIDER`, `WEBRTC_ICE_CREDENTIALS_URL`, `WEBRTC_ICE_API_KEY`; Metered (`METERED_APP_NAME`, `METERED_API_KEY` or `METERED_CREDENTIALS_URL`); Cloudflare Calls TURN (`CLOUDFLARE_TURN_KEY_ID`, `CLOUDFLARE_TURN_API_TOKEN`, optional `CLOUDFLARE_TURN_TTL`); Xirsys (`XIRSYS_IDENT`, `XIRSYS_SECRET`, `XIRSYS_CHANNEL`, optional `XIRSYS_HOST`); Twilio NTS (`TWILIO_NTS_ENABLED=true`, `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`).

### 5. Direct SIP (`SIPTransport` / baresip)
- Configure `transports.sip` (`domain`, `user`, `transport: udp|tcp|tls`, `secretRef`).
- Per-session SIP dial-out overrides from public callers are blocked by default (`allowSessionOverrides: false`) to prevent toll fraud.
- **Cold & warm transfers:** Calling `POST /v1/sessions/{id}/transfer` (or `POST /v1/public/{agent}/sessions/{id}/transfer`) on a Direct SIP session sends an HMAC-signed `POST /transfer` to the runner pod. `voiceplane-runner` automatically dispatches to any registered `args.register_transfer_handler()` / `args.on_transfer` callback, or directly to the session's Pipecat `SIPTransport` (`sip_refer` for blind/cold transfers and `sip_attended_transfer` for warm consult transfers, auto-captured from `create_transport` / `SIPTransport.__init__` or bound via `args.register_transport(transport)`).

### 6. Daily & Media over QUIC (MOQ)
- **Daily:** Configure `VOICEPLANE_DAILY_API_KEY` (or per-agent `transports.daily.{apiUrl, secretRef}`) and call `/start` with `createDailyRoom: true` to receive `dailyRoom` and `dailyToken`.
- **MOQ:** Configure `VOICEPLANE_MOQ_RELAY_URL` or per-agent `transports.moq.{relayUrl, internalRelayUrl, verifySsl}` for WebTransport relay sessions (public caller relay overrides disabled by default via `allowSessionOverrides: false`).
