"""Zero-cluster local laptop test server (`voiceplane-runner --dev`).

Provides a self-contained HTML+JS Local Voice Playground supporting SmallWebRTC and WebSocket
microphone/speaker sessions, DTMF keypad testing, WAV call recording playback, and live
Call Session Timeline inspection without Kubernetes, Redis, or Voiceplane Gateway.
"""

from __future__ import annotations

import os
import secrets
import sys
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.models import ActivatePodRequest

if TYPE_CHECKING:
    from voiceplane_runner.server import AgentRunner


class DevStartRequest(BaseModel):
    transport: LiteralTransport = "smallwebrtc"
    body: dict[str, Any] = Field(default_factory=dict)
    captureTranscripts: bool = True
    captureToolPayloads: bool = True
    recordAudio: bool = True
    telephonyProvider: str | None = None


LiteralTransport = str


_PLAYGROUND_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Voiceplane Local Voice Playground (--dev)</title>
<style>
  :root {
    --bg: #0b1020;
    --panel: #131a2e;
    --border: #253152;
    --text: #e6ecff;
    --muted: #8ea0c8;
    --accent: #4f8cff;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
    background: var(--bg); color: var(--text); padding: 24px;
  }
  .wrap { max-width: 1120px; margin: 0 auto; display: grid; gap: 18px; }
  header {
    display: flex; align-items: center; justify-content: space-between;
    background: var(--panel); border: 1px solid var(--border);
    padding: 16px 20px; border-radius: 12px;
  }
  h1 { margin: 0; font-size: 18px; font-weight: 600; }
  .sub { font-size: 13px; color: var(--muted); margin-top: 4px; }
  .badge {
    padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
    text-transform: uppercase; letter-spacing: 0.04em; background: #1e293b; color: var(--muted);
  }
  .badge.warm { background: rgba(34,197,94,0.16); color: var(--ok); }
  .badge.active { background: rgba(79,140,255,0.2); color: var(--accent); }
  .grid { display: grid; grid-template-columns: 360px 1fr; gap: 18px; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border);
    border-radius: 12px; padding: 18px;
  }
  .card h2 { margin: 0 0 12px; font-size: 14px; text-transform: uppercase; color: var(--muted); }
  label { display: block; font-size: 12px; color: var(--muted); margin: 10px 0 4px; }
  select, textarea, input[type="text"] {
    width: 100%; background: #0d1324; color: var(--text);
    border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 13px;
  }
  textarea { min-height: 70px; font-family: ui-monospace, monospace; }
  .row { display: flex; gap: 8px; margin-top: 14px; align-items: center; }
  button {
    cursor: pointer; border: none; border-radius: 8px; padding: 9px 14px;
    font-weight: 600; font-size: 13px; color: white; background: var(--accent);
  }
  button.stop { background: var(--err); }
  button.secondary { background: #263354; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .metrics { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
  .metric {
    background: #0d1324; border: 1px solid var(--border); border-radius: 8px;
    padding: 8px 12px; font-size: 12px;
  }
  .metric strong { display: block; font-size: 15px; margin-top: 2px; }
  .events {
    max-height: 460px; overflow-y: auto; display: flex; flex-direction: column; gap: 8px;
  }
  .ev {
    background: #0d1324; border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 12px; font-size: 13px;
  }
  .ev-head { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); }
  .ev-title { font-weight: 600; margin-top: 3px; }
  .ev-text { margin-top: 4px; color: #cbd5e1; white-space: pre-wrap; }
  .keypad { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin-top: 8px; }
  .keypad button { padding: 7px 0; background: #1e2946; font-family: monospace; }
  audio { width: 100%; margin-top: 10px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Voiceplane Local Voice Playground</h1>
      <div class="sub">
        Zero-cluster laptop runner (--dev) &bull; SmallWebRTC + WebSocket + Live Timeline
      </div>
    </div>
    <span id="stateBadge" class="badge">connecting</span>
  </header>

  <div class="grid">
    <div class="card">
      <h2>Session Controls</h2>
      <label for="transport">Transport</label>
      <select id="transport">
        <option value="smallwebrtc">SmallWebRTC (Browser Mic / Speaker)</option>
        <option value="websocket">WebSocket (16kHz PCM / JSON)</option>
      </select>

      <label for="bodyJson">Custom Session Body (JSON)</label>
      <textarea id="bodyJson">{}</textarea>

      <label style="display:flex;align-items:center;gap:8px;margin-top:10px;">
        <input type="checkbox" id="recordAudio" checked /> Record 16kHz WAV Call Audio
      </label>

      <div class="row">
        <button id="startBtn" onclick="startSession()">Start Session</button>
        <button id="stopBtn" class="stop" onclick="stopSession()" disabled>Stop</button>
      </div>
      <div id="connStatus" class="sub" style="margin-top:10px;">Idle</div>
      <audio id="remoteAudio" autoplay playsinline></audio>

      <h2 style="margin-top:20px;">DTMF Keypad (/dtmf)</h2>
      <div class="keypad">
        <button onclick="sendDtmf('1')">1</button><button onclick="sendDtmf('2')">2</button>
        <button onclick="sendDtmf('3')">3</button><button onclick="sendDtmf('A')">A</button>
        <button onclick="sendDtmf('4')">4</button><button onclick="sendDtmf('5')">5</button>
        <button onclick="sendDtmf('6')">6</button><button onclick="sendDtmf('B')">B</button>
        <button onclick="sendDtmf('7')">7</button><button onclick="sendDtmf('8')">8</button>
        <button onclick="sendDtmf('9')">9</button><button onclick="sendDtmf('C')">C</button>
        <button onclick="sendDtmf('*')">*</button><button onclick="sendDtmf('0')">0</button>
        <button onclick="sendDtmf('#')">#</button><button onclick="sendDtmf('D')">D</button>
      </div>

      <div id="wsBox" style="display:none;margin-top:16px;">
        <label for="wsText">Send WebSocket Text Frame</label>
        <div class="row" style="margin-top:4px;">
          <input type="text" id="wsText" placeholder='{"hello":"bot"}' />
          <button class="secondary" onclick="sendWsText()">Send</button>
        </div>
      </div>

      <div id="recBox" style="display:none;margin-top:16px;">
        <h2>Last Recorded Call (.wav)</h2>
        <audio id="recPlayer" controls></audio>
      </div>
    </div>

    <div class="card">
      <h2>Live Call Session Timeline</h2>
      <div class="metrics" id="metricsBar">
        <div class="metric">Events<strong id="mEvents">0</strong></div>
        <div class="metric">LLM TTFB<strong id="mTtfb">—</strong></div>
        <div class="metric">TTS TTFA<strong id="mTtfa">—</strong></div>
        <div class="metric">LLM Tokens<strong id="mTokens">0</strong></div>
        <div class="metric">TTS Chars<strong id="mChars">0</strong></div>
      </div>
      <div class="events" id="eventsList">
        <div class="sub">
          Start a session to inspect live transcripts, tool calls, DTMF, and latencies.
        </div>
      </div>
    </div>
  </div>
</div>

<script>
let pc = null;
let ws = null;
let localStream = null;
let lastRecSession = null;

function setStatus(msg) {
  document.getElementById('connStatus').textContent = msg;
}

async function startSession() {
  const transport = document.getElementById('transport').value;
  let body = {};
  try {
    body = JSON.parse(document.getElementById('bodyJson').value || '{}');
  } catch (e) {
    setStatus('Invalid JSON in Session Body');
    return;
  }
  const recordAudio = document.getElementById('recordAudio').checked;
  document.getElementById('startBtn').disabled = true;
  setStatus('Activating local runner...');

  try {
    const res = await fetch('/dev/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        transport, body, recordAudio, captureTranscripts: true, captureToolPayloads: true
      })
    });
    if (!res.ok) throw new Error(await res.text());
    const info = await res.json();
    document.getElementById('stopBtn').disabled = false;

    if (transport === 'smallwebrtc') {
      await connectWebRTC(info.offerUrl);
    } else {
      await connectWebSocket(info.wsUrl);
    }
  } catch (err) {
    setStatus('Error: ' + err.message);
    document.getElementById('startBtn').disabled = false;
  }
}

async function connectWebRTC(offerUrl) {
  localStream = await navigator.mediaDevices.getUserMedia({audio: true});
  pc = new RTCPeerConnection();
  localStream.getTracks().forEach(t => pc.addTrack(t, localStream));
  pc.ontrack = (ev) => {
    const audio = document.getElementById('remoteAudio');
    audio.srcObject = ev.streams[0];
  };
  pc.onconnectionstatechange = () => {
    setStatus('WebRTC: ' + pc.connectionState);
    if (['closed', 'failed', 'disconnected'].includes(pc.connectionState)) cleanupClient();
  };
  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  await new Promise((resolve) => {
    if (pc.iceGatheringState === 'complete') return resolve();
    const check = () => {
      if (pc.iceGatheringState === 'complete') {
        pc.removeEventListener('icegatheringstatechange', check);
        resolve();
      }
    };
    pc.addEventListener('icegatheringstatechange', check);
    setTimeout(resolve, 1500);
  });
  const ansRes = await fetch(offerUrl, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sdp: pc.localDescription.sdp, type: pc.localDescription.type})
  });
  if (!ansRes.ok) throw new Error(await ansRes.text());
  const ans = await ansRes.json();
  await pc.setRemoteDescription({sdp: ans.sdp, type: ans.type || 'answer'});
  setStatus('WebRTC connected');
}

async function connectWebSocket(wsUrl) {
  ws = new WebSocket(wsUrl);
  ws.binaryType = 'arraybuffer';
  document.getElementById('wsBox').style.display = 'block';
  ws.onopen = () => setStatus('WebSocket connected: ' + wsUrl);
  ws.onclose = () => { setStatus('WebSocket closed'); cleanupClient(); };
  ws.onerror = () => setStatus('WebSocket error');
}

function sendWsText() {
  const input = document.getElementById('wsText');
  if (ws && ws.readyState === WebSocket.OPEN && input.value) {
    ws.send(input.value);
    input.value = '';
  }
}

async function sendDtmf(digits) {
  await fetch('/dtmf', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({digits})
  });
}

function cleanupClient() {
  if (pc) { try { pc.close(); } catch {} pc = null; }
  if (ws) { try { ws.close(); } catch {} ws = null; }
  if (localStream) { localStream.getTracks().forEach(t => t.stop()); localStream = null; }
  document.getElementById('wsBox').style.display = 'none';
  document.getElementById('startBtn').disabled = false;
  document.getElementById('stopBtn').disabled = true;
}

async function stopSession() {
  cleanupClient();
  await fetch('/dev/stop', {method: 'POST'});
  setStatus('Stopped');
}

function esc(s) {
  const m = {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
  return String(s ?? '').replace(/[&<>"']/g, c => m[c]);
}

async function pollTimeline() {
  try {
    const res = await fetch('/dev/timeline');
    if (!res.ok) return;
    const data = await res.json();
    const badge = document.getElementById('stateBadge');
    badge.textContent = data.state;
    badge.className = 'badge ' + data.state;

    const m = data.metrics || {};
    const evs = data.events || [];
    document.getElementById('mEvents').textContent = evs.length;
    document.getElementById('mTtfb').textContent = m.ttfbMs != null ? m.ttfbMs + ' ms' : '—';
    document.getElementById('mTtfa').textContent = m.ttfaMs != null ? m.ttfaMs + ' ms' : '—';
    document.getElementById('mTokens').textContent = m.llmTokens ?? 0;
    document.getElementById('mChars').textContent = m.ttsChars ?? 0;

    if (evs.length > 0) {
      const box = document.getElementById('eventsList');
      box.innerHTML = evs.map(e => `
        <div class="ev">
          <div class="ev-head">
            <span>#${esc(e.seq)} &bull; ${esc(e.category)} &bull; ${esc(e.eventType)}</span>
            <span>+${esc(e.offsetMs)}ms${
              e.durationMs != null ? ' (' + esc(e.durationMs) + 'ms)' : ''
            }</span>
          </div>
          <div class="ev-title">${esc(e.title)}</div>
          ${e.text ? `<div class="ev-text">${esc(e.text)}</div>` : ''}
        </div>
      `).join('');
    }
    if (data.hasRecording && data.state === 'warm' && lastRecSession !== data.sessionId) {
      lastRecSession = data.sessionId;
      document.getElementById('recBox').style.display = 'block';
      document.getElementById('recPlayer').src = '/dev/recording?t=' + Date.now();
    }
  } catch {}
}

setInterval(pollTimeline, 600);
pollTimeline();
</script>
</body>
</html>
"""


def configure_dev_runner(runner: AgentRunner) -> AgentRunner:
    """Configure an ``AgentRunner`` instance for zero-cluster local `--dev` execution."""
    os.environ["VOICEPLANE_RUNNER_INSECURE_DEV"] = "true"
    runner.dev_mode = True
    runner.reuse_policy = ReusePolicy.COOLDOWN
    runner.auto_exit_on_complete = False
    return runner


def mount_dev_routes(app: FastAPI, runner: AgentRunner) -> None:
    """Attach `/`, `/dev`, `/dev/start`, `/dev/stop`, `/dev/timeline`, and `/dev/recording`."""
    configure_dev_runner(runner)

    @app.get("/", response_class=HTMLResponse)
    @app.get("/dev", response_class=HTMLResponse)
    async def dev_playground() -> HTMLResponse:
        return HTMLResponse(_PLAYGROUND_HTML)

    @app.post("/dev/start")
    async def dev_start(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if raw.strip():
            try:
                req_body = DevStartRequest.model_validate_json(raw)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Invalid /dev/start payload") from exc
        else:
            req_body = DevStartRequest()

        norm_transport = req_body.transport.strip().lower()
        if norm_transport in ("webrtc", "whip", "smallwebrtc"):
            transport = TransportType.SMALLWEBRTC
        elif norm_transport == "websocket":
            transport = TransportType.WEBSOCKET
        else:
            raise HTTPException(
                status_code=400,
                detail="Local --dev playground supports 'smallwebrtc' or 'websocket'",
            )

        if runner.state in (PodState.ACTIVE, PodState.DRAINING):
            await runner.stop_active_session(reason="dev_restart")

        session_id = f"dev-{secrets.token_hex(6)}"
        activate_req = ActivatePodRequest(
            sessionId=session_id,
            agentName="local-dev",
            transport=transport,
            body=req_body.body,
            captureTranscripts=req_body.captureTranscripts,
            captureToolPayloads=req_body.captureToolPayloads,
            recordAudio=req_body.recordAudio,
            telephonyProvider=req_body.telephonyProvider,
        )
        await runner.activate(activate_req)

        scheme = request.url.scheme or "http"
        ws_scheme = "wss" if scheme == "https" else "ws"
        fallback_host = f"{request.url.hostname or '127.0.0.1'}:{request.url.port or 8080}"
        host_hdr = request.headers.get("host") or fallback_host
        return {
            "sessionId": session_id,
            "transport": transport.value,
            "wsUrl": f"{ws_scheme}://{host_hdr}/ws/{session_id}",
            "offerUrl": f"{scheme}://{host_hdr}/api/offer",
        }

    @app.post("/dev/stop")
    async def dev_stop() -> dict[str, Any]:
        res = await runner.stop_active_session(reason="dev_stop")
        return {**res, "state": runner.state}

    @app.get("/dev/timeline")
    async def dev_timeline() -> dict[str, Any]:
        collector = runner.current_or_last_timeline
        active_sid = runner._active_request.sessionId if runner._active_request else None
        return {
            "state": str(runner.state),
            "sessionId": collector.session_id if collector is not None else active_sid,
            "events": (
                [ev.model_dump(mode="json") for ev in collector.recorded_events]
                if collector is not None
                else []
            ),
            "metrics": collector.summary_metrics() if collector is not None else {},
            "hasRecording": runner._last_recording_wav is not None,
        }

    @app.get("/dev/recording")
    async def dev_recording() -> Response:
        if runner._last_recording_wav is None:
            raise HTTPException(status_code=404, detail="No recorded WAV audio available")
        return Response(content=runner._last_recording_wav, media_type="audio/wav")


def create_dev_runner_app(
    runner: AgentRunner,
    register_routes_fn: Any = None,
) -> FastAPI:
    """Convenience builder creating a FastAPI runner app in `--dev` playground mode."""
    from voiceplane_runner.server import create_runner_app

    configure_dev_runner(runner)
    return create_runner_app(runner, register_routes_fn=register_routes_fn, dev_mode=True)


def create_dev_app_from_env() -> FastAPI:
    """Uvicorn factory used by ``voiceplane dev --reload`` to re-import the bot on file changes."""
    from voiceplane_runner.server import AgentRunner, load_bot_entrypoint

    extra_paths = os.getenv("VOICEPLANE_DEV_SYS_PATH", "")
    for entry in reversed([p for p in extra_paths.split(os.pathsep) if p]):
        if entry not in sys.path:
            sys.path.insert(0, entry)

    target = os.getenv("VOICEPLANE_DEV_BOT_TARGET", "bot:bot")
    bot_fn, prewarm_fn, register_routes_fn = load_bot_entrypoint(target)
    runner = AgentRunner(
        bot_fn=bot_fn,
        prewarm_fn=prewarm_fn,
        reuse_policy=ReusePolicy.COOLDOWN,
        auto_exit_on_complete=False,
    )
    return create_dev_runner_app(runner, register_routes_fn=register_routes_fn)


__all__ = [
    "DevStartRequest",
    "configure_dev_runner",
    "create_dev_app_from_env",
    "create_dev_runner_app",
    "mount_dev_routes",
]
