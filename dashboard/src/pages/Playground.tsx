import React, { useEffect, useRef, useState } from "react";
import { Room, RoomEvent, Track } from "livekit-client";
import { Mic, MicOff, PhoneCall, PhoneOff, Send } from "lucide-react";
import { api, type AgentResponse, type StartSessionResponse } from "../api/client";

interface Props {
  agents: AgentResponse[];
  onRefresh: () => void;
}

export function Playground({ agents, onRefresh }: Props) {
  const [selectedAgent, setSelectedAgent] = useState(agents[0]?.name || "");
  const [transport, setTransport] = useState<"livekit" | "websocket">("livekit");
  const [session, setSession] = useState<StartSessionResponse | null>(null);
  const [connected, setConnected] = useState(false);
  const [micEnabled, setMicEnabled] = useState(false);
  const [logs, setLogs] = useState<string[]>([]);
  const [wsInput, setWsInput] = useState("");

  const roomRef = useRef<Room | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const audioContainerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!selectedAgent && agents.length > 0) {
      setSelectedAgent(agents[0].name);
    }
  }, [agents, selectedAgent]);

  function log(msg: string) {
    setLogs((prev) => [...prev.slice(-100), `[${new Date().toLocaleTimeString()}] ${msg}`]);
  }

  async function handleConnect() {
    if (!selectedAgent) return;
    setLogs([]);
    log(`Calling POST /v1/public/${selectedAgent}/start (${transport})...`);
    try {
      const startResp = await api.startSession(selectedAgent, transport, {
        source: "dashboard-playground"
      });
      setSession(startResp);
      log(
        `Session ${startResp.sessionId.slice(0, 12)} claimed pod ${startResp.podName} (rev:${startResp.revision})`
      );

      if (transport === "livekit" && startResp.livekitUrl && startResp.livekitToken) {
        const room = new Room();
        roomRef.current = room;
        room.on(RoomEvent.TrackSubscribed, (track) => {
          if (track.kind === Track.Kind.Audio && audioContainerRef.current) {
            const el = track.attach();
            audioContainerRef.current.appendChild(el);
            log("Subscribed to remote agent audio track");
          }
        });
        room.on(RoomEvent.ParticipantConnected, (p) => {
          log(`Participant joined room: ${p.identity}`);
        });
        room.on(RoomEvent.Disconnected, () => {
          log("Disconnected from LiveKit room");
          setConnected(false);
          setMicEnabled(false);
        });
        await room.connect(startResp.livekitUrl, startResp.livekitToken);
        log(`Connected to LiveKit room '${startResp.roomName}'`);
        setConnected(true);
      } else if (transport === "websocket" && startResp.wsUrl) {
        const ws = new WebSocket(startResp.wsUrl);
        wsRef.current = ws;
        ws.onopen = () => {
          log("WebSocket connected through Session Gateway proxy");
          setConnected(true);
        };
        ws.onmessage = (ev) => log(`← ${String(ev.data)}`);
        ws.onclose = () => {
          log("WebSocket closed");
          setConnected(false);
        };
      }
      onRefresh();
    } catch (err) {
      log(`Error: ${String(err)}`);
    }
  }

  async function handleToggleMic() {
    if (!roomRef.current) return;
    const next = !micEnabled;
    await roomRef.current.localParticipant.setMicrophoneEnabled(next);
    setMicEnabled(next);
    log(next ? "Microphone enabled" : "Microphone muted");
  }

  async function handleDisconnect() {
    if (roomRef.current) {
      await roomRef.current.disconnect();
      roomRef.current = null;
    }
    if (wsRef.current) {
      wsRef.current.close();
      wsRef.current = null;
    }
    if (session) {
      try {
        await api.stopSession(session.sessionId);
      } catch {
        // session may already be closed
      }
    }
    setConnected(false);
    setMicEnabled(false);
    setSession(null);
    onRefresh();
  }

  function sendWsMessage(e: React.FormEvent) {
    e.preventDefault();
    if (!wsRef.current || !wsInput.trim()) return;
    wsRef.current.send(wsInput);
    log(`→ ${wsInput}`);
    setWsInput("");
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-lg font-semibold text-white">Live Voice &amp; Transport Playground</h1>
        <p className="text-xs text-slate-400">
          Claim a pre-warmed pod and connect live over LiveKit WebRTC or WebSocket proxy.
        </p>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <label className="block text-xs">
            <span className="text-slate-400">Target Agent</span>
            <select
              value={selectedAgent}
              onChange={(e) => setSelectedAgent(e.target.value)}
              disabled={connected}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            >
              {agents.length === 0 && <option value="">No agents deployed</option>}
              {agents.map((a) => (
                <option key={a.name} value={a.name}>
                  {a.name} ({a.counts.warm} warm)
                </option>
              ))}
            </select>
          </label>

          <label className="block text-xs">
            <span className="text-slate-400">Transport</span>
            <select
              value={transport}
              onChange={(e) => setTransport(e.target.value as "livekit" | "websocket")}
              disabled={connected}
              className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            >
              <option value="livekit">LiveKit WebRTC</option>
              <option value="websocket">WebSocket Proxy</option>
            </select>
          </label>

          <div className="flex gap-2">
            {!connected ? (
              <button
                onClick={handleConnect}
                disabled={!selectedAgent}
                className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-emerald-600 px-4 py-2.5 text-xs font-semibold text-white hover:bg-emerald-500 disabled:opacity-50"
              >
                <PhoneCall className="h-4 w-4" /> Start &amp; Connect
              </button>
            ) : (
              <>
                {transport === "livekit" && (
                  <button
                    onClick={handleToggleMic}
                    className={`flex flex-1 items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-xs font-semibold text-white ${
                      micEnabled ? "bg-sky-600 hover:bg-sky-500" : "bg-slate-700 hover:bg-slate-600"
                    }`}
                  >
                    {micEnabled ? <Mic className="h-4 w-4" /> : <MicOff className="h-4 w-4" />}
                    {micEnabled ? "Mic On" : "Enable Mic"}
                  </button>
                )}
                <button
                  onClick={handleDisconnect}
                  className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-rose-600 px-3 py-2.5 text-xs font-semibold text-white hover:bg-rose-500"
                >
                  <PhoneOff className="h-4 w-4" /> Hang Up
                </button>
              </>
            )}
          </div>

          {session && (
            <div className="space-y-1 rounded-lg bg-slate-950 p-3 font-mono text-[11px] text-slate-400">
              <div>session: {session.sessionId.slice(0, 16)}</div>
              <div>pod: {session.podName}</div>
              {session.roomName && <div>room: {session.roomName}</div>}
            </div>
          )}
          <div ref={audioContainerRef} className="hidden" />
        </div>

        <div className="flex flex-col rounded-xl border border-slate-800 bg-slate-900/70 p-5 lg:col-span-2">
          <div className="mb-2 text-xs font-semibold uppercase tracking-wider text-slate-400">
            Session Event Console
          </div>
          <div className="h-72 flex-1 overflow-auto rounded-lg bg-slate-950 p-3 font-mono text-xs text-slate-300">
            {logs.length === 0 ? (
              <span className="text-slate-600">Ready to connect...</span>
            ) : (
              logs.map((l, i) => <div key={i}>{l}</div>)
            )}
          </div>
          {connected && transport === "websocket" && (
            <form onSubmit={sendWsMessage} className="mt-3 flex gap-2">
              <input
                value={wsInput}
                onChange={(e) => setWsInput(e.target.value)}
                placeholder="Send a WebSocket message to the active pod..."
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
              />
              <button
                type="submit"
                className="inline-flex items-center gap-1 rounded-lg bg-sky-600 px-3 py-2 text-xs font-semibold text-white hover:bg-sky-500"
              >
                <Send className="h-3.5 w-3.5" /> Send
              </button>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
