# WebSocket / Twilio Media Streams example

A minimal agent for checking the WebSocket and telephony path end to end, without AI provider
keys. `bot.py` accepts the carrier's Media Streams socket, logs the call, answers every JSON
frame with `{"event": "ack", ...}`, and hangs up on the carrier's `stop` event. It runs no
speech pipeline. For a full Pipecat voice pipeline, start from
[`examples/livekit-agent`](../livekit-agent/).

## Deploy

On a cluster from the main [quickstart](../../README.md#quickstart-local-kind-cluster), signed
in with the CLI:

```bash
.venv/bin/voiceplane deploy -f examples/websocket-twilio-agent/voiceplane.toml
.venv/bin/voiceplane agent status example-websocket-agent
```

`bot_file` uploads `bot.py` to the cluster, where it runs on the platform's `runner-base`
image, so there is no image to build.

## Try it

- **Browser:** open the dashboard's Voice Playground, pick `example-websocket-agent` and the
  WebSocket transport (or the PSTN simulation for the Twilio framing), and connect. Every frame
  you send is acknowledged.
- **Twilio:** point a Twilio number's voice webhook at
  `https://<gateway>/v1/public/example-websocket-agent/telephony/twilio/webhook` and
  authenticate it as described in
  [Telephony Media Streams](../../docs/bots-and-transports.md#3-telephony-media-streams-all-7-pipecat-serializers). The webhook answers with
  TwiML that opens the Media Stream to this agent.

## Run locally

```bash
.venv/bin/voiceplane dev examples/websocket-twilio-agent/bot.py
```

Pick **WebSocket** in the local playground and send a text frame: the bot answers with an
`ack`.
