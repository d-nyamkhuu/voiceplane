import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  Bell,
  Check,
  Copy,
  Mic,
  MicOff,
  PhoneCall,
  PhoneOff,
  Plus,
  Send,
  Terminal,
  Trash2,
  Volume2,
  VolumeX
} from "lucide-react";
import {
  LocalTrack,
  RemoteTrack,
  Room,
  RoomEvent,
  Track,
  type AudioCaptureOptions
} from "livekit-client";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type StartSessionResponse,
  type TelephonyProviderName,
  type TransportName
} from "../api/client";
import { AudioWaveform } from "../components/AudioWaveform";
import { CopyChip, ScopeGuardBanner, type OrgOption } from "../components/ui";
import { useCopyFeedback } from "../hooks/useCopyFeedback";

type PlaygroundMode = TransportName | "telephony";

const TELEPHONY_OPTIONS: Array<{ id: TelephonyProviderName; label: string }> = [
  { id: "twilio", label: "Twilio (TwiML / μ-law 8kHz)" },
  { id: "telnyx", label: "Telnyx (TeXML / μ-law 8kHz)" },
  { id: "plivo", label: "Plivo (XML / μ-law 8kHz)" },
  { id: "exotel", label: "Exotel (Media Streams / μ-law 8kHz)" },
  { id: "vonage", label: "Vonage (NCCO / L16 16kHz)" },
  { id: "jambonz", label: "Jambonz (listen / L16 8kHz)" },
  { id: "genesys", label: "Genesys (AudioHook / μ-law 8kHz)" }
];

function decodeMulawByte(uVal: number): number {
  const u = ~uVal & 0xff;
  const sign = u & 0x80;
  const exponent = (u >> 4) & 0x07;
  const mantissa = u & 0x0f;
  let sample = ((mantissa << 3) + 0x84) << exponent;
  sample -= 0x84;
  return sign ? -sample : sample;
}

function mulawBytesToPcm16Buffer(bytes: Uint8Array): ArrayBuffer {
  const out = new Int16Array(bytes.length);
  for (let i = 0; i < bytes.length; i++) {
    out[i] = decodeMulawByte(bytes[i]);
  }
  return out.buffer as ArrayBuffer;
}

function base64ToUint8Array(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

function encodeMulawSample(sample: number): number {
  const BIAS = 0x84;
  const CLIP = 32635;
  let sign = 0;
  let pcm = sample;
  if (pcm < 0) {
    sign = 0x80;
    pcm = -pcm;
  }
  if (pcm > CLIP) pcm = CLIP;
  pcm += BIAS;
  let exponent = 7;
  for (let expMask = 0x4000; (pcm & expMask) === 0 && exponent > 0; exponent--, expMask >>= 1) {
    // locate μ-law segment
  }
  const mantissa = (pcm >> (exponent + 3)) & 0x0f;
  return ~(sign | (exponent << 4) | mantissa) & 0xff;
}

function pcm16ToMulawBytes(samples: Int16Array): Uint8Array {
  const out = new Uint8Array(samples.length);
  for (let i = 0; i < samples.length; i++) {
    out[i] = encodeMulawSample(samples[i]);
  }
  return out;
}

function uint8ArrayToBase64(bytes: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) {
    bin += String.fromCharCode(bytes[i]);
  }
  return btoa(bin);
}

function resolveGatewayWsUrl(rawUrl: string): string {
  const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
  if (rawUrl.startsWith("/")) {
    return `${wsProto}//${window.location.host}${rawUrl}`;
  }
  try {
    const parsed = new URL(rawUrl);
    if (
      parsed.hostname === "localhost" ||
      parsed.hostname === "127.0.0.1" ||
      parsed.hostname === "0.0.0.0" ||
      parsed.pathname.startsWith("/ws/")
    ) {
      return `${wsProto}//${window.location.host}${parsed.pathname}${parsed.search}`;
    }
  } catch {
    // keep rawUrl if not parseable
  }
  return rawUrl;
}

interface Props {
  agents: AgentResponse[];
  organizations: OrgOption[];
  initialAgent?: string | null;
  onConsumeInitialAgent?: () => void;
  onSelectedAgentChange?: (agentName: string) => void;
  onActiveCallChange?: (active: boolean) => void;
  onSwitchOrg: (ns: string) => void;
  onNavigate?: (tab: string, opts?: { openDeploy?: boolean }) => void;
  onInspectPodLogs?: (podName: string, podNamespace: string) => void;
  onRefresh: () => void;
}

interface LogRow {
  id: number;
  time: string;
  message: string;
}

interface MediaDeviceItem {
  deviceId: string;
  label: string;
}

function isSafeExternalUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:";
  } catch {
    return false;
  }
}

const BASE_URL = import.meta.env.BASE_URL || "/";
const PCM_CAPTURE_WORKLET_URL = `${BASE_URL.endsWith("/") ? BASE_URL : `${BASE_URL}/`}pcm-capture-worklet.js`;

const loadedWorkletContexts = new WeakSet<AudioContext>();

async function ensurePcmCaptureWorklet(ctx: AudioContext): Promise<boolean> {
  if (!ctx.audioWorklet) return false;
  if (loadedWorkletContexts.has(ctx)) return true;
  try {
    await ctx.audioWorklet.addModule(PCM_CAPTURE_WORKLET_URL);
    loadedWorkletContexts.add(ctx);
    return true;
  } catch {
    return false;
  }
}

async function enumerateAudioDevices(): Promise<{
  mics: MediaDeviceItem[];
  speakers: MediaDeviceItem[];
} | null> {
  if (!navigator.mediaDevices?.enumerateDevices) return null;
  try {
    const list = await navigator.mediaDevices.enumerateDevices();
    const mics = list
      .filter((d) => d.kind === "audioinput" && d.deviceId)
      .map((d, idx) => ({
        deviceId: d.deviceId,
        label: d.label || `Microphone ${idx + 1}`
      }));
    const speakers = list
      .filter((d) => d.kind === "audiooutput" && d.deviceId)
      .map((d, idx) => ({
        deviceId: d.deviceId,
        label: d.label || `Speaker ${idx + 1}`
      }));
    return { mics, speakers };
  } catch {
    // Browser may restrict enumeration prior to permission
    return null;
  }
}

/** How often the Playground checks whether its own session ended elsewhere. */
const SESSION_END_CHECK_MS = 3000;

function formatElapsed(seconds: number): string {
  const m = Math.floor(seconds / 60)
    .toString()
    .padStart(2, "0");
  const s = (seconds % 60).toString().padStart(2, "0");
  return `${m}:${s}`;
}

function downsampleToInt16(input: Float32Array, inputRate: number, targetRate: number): Int16Array {
  if (inputRate === targetRate) {
    const out = new Int16Array(input.length);
    for (let i = 0; i < input.length; i++) {
      const clamped = Math.max(-1, Math.min(1, input[i]));
      out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
    }
    return out;
  }
  const ratio = inputRate / targetRate;
  const outLength = Math.floor(input.length / ratio);
  const out = new Int16Array(outLength);
  for (let i = 0; i < outLength; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let count = 0;
    for (let j = start; j < end; j++) {
      sum += input[j];
      count++;
    }
    const sample = count > 0 ? sum / count : 0;
    const clamped = Math.max(-1, Math.min(1, sample));
    out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
  }
  return out;
}

export function Playground({
  agents,
  organizations,
  initialAgent,
  onConsumeInitialAgent,
  onSelectedAgentChange,
  onActiveCallChange,
  onSwitchOrg,
  onNavigate,
  onInspectPodLogs,
  onRefresh
}: Props) {
  const activeNamespace = getActiveNamespace();
  const isAllOrgs = activeNamespace === "*";

  const [chosenAgent, setChosenAgent] = useState(initialAgent || agents[0]?.name || "");
  const { copied: copiedLogs, copy: copyLogs } = useCopyFeedback(1500);
  const consoleRef = useRef<HTMLDivElement | null>(null);
  const [transport, setTransport] = useState<PlaygroundMode>(() => {
    if (initialAgent) {
      const found = agents.find((a) => a.name === initialAgent);
      if (found) return found.spec.transports.default;
    }
    return "livekit";
  });
  const [telephonyCarrier, setTelephonyCarrier] = useState<TelephonyProviderName>("twilio");
  const [sipDomain, setSipDomain] = useState("");
  const [sipUser, setSipUser] = useState("voiceplane");
  const [sipDialoutUri, setSipDialoutUri] = useState("");
  const [moqRelayUrl, setMoqRelayUrl] = useState("");
  const [customIceUrl, setCustomIceUrl] = useState("");
  const [customTurnUser, setCustomTurnUser] = useState("");
  const [customTurnCred, setCustomTurnCred] = useState("");
  const [session, setSession] = useState<StartSessionResponse | null>(null);
  const [connecting, setConnecting] = useState(false);
  const [connected, setConnected] = useState(false);
  const [micEnabled, setMicEnabled] = useState(false);
  const [autoEnableMic, setAutoEnableMic] = useState(true);
  const [speakerMuted, setSpeakerMuted] = useState(false);
  const [speakerVolume, setSpeakerVolume] = useState(0.9);
  const [audioBlocked, setAudioBlocked] = useState(false);
  const [micDevices, setMicDevices] = useState<MediaDeviceItem[]>([]);
  const [speakerDevices, setSpeakerDevices] = useState<MediaDeviceItem[]>([]);
  const [selectedMicId, setSelectedMicId] = useState("");
  const [selectedSpeakerId, setSelectedSpeakerId] = useState("");
  const [claimMs, setClaimMs] = useState<number | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [logs, setLogs] = useState<LogRow[]>([]);
  const [wsInput, setWsInput] = useState("");
  const logSeqRef = useRef(0);
  const connectGenRef = useRef(0);

  const roomRef = useRef<Room | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const pcRef = useRef<RTCPeerConnection | null>(null);
  const dcRef = useRef<RTCDataChannel | null>(null);
  const swTransceiverRef = useRef<RTCRtpTransceiver | null>(null);
  const swMicStreamRef = useRef<MediaStream | null>(null);
  // Bumped by stopWsMic / stopSmallWebRtc: an enable still awaiting getUserMedia when the mic is
  // stopped, muted, re-enabled or the call hangs up sees a newer generation and drops its stream.
  const micGenRef = useRef(0);
  const swMicPendingRef = useRef(false);
  const telephonyStreamIdRef = useRef<string>("");
  const telephonyChunkSeqRef = useRef<number>(0);
  const genesysSeqRef = useRef<number>(0);
  const sessionRef = useRef<StartSessionResponse | null>(null);
  const stoppedIdsRef = useRef<Set<string>>(new Set());
  const audioContainerRef = useRef<HTMLDivElement | null>(null);
  const attachedElementsRef = useRef<Map<string, HTMLMediaElement>>(new Map());

  // Web Audio metering & WebSocket PCM I/O refs
  const audioCtxRef = useRef<AudioContext | null>(null);
  const micAnalyserRef = useRef<AnalyserNode | null>(null);
  const wsAgentAnalyserRef = useRef<AnalyserNode | null>(null);
  const remoteAgentAnalyserRef = useRef<AnalyserNode | null>(null);
  const agentAnalyserRef = useRef<AnalyserNode | null>(null);
  const micSourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const agentSourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const wsMicStreamRef = useRef<MediaStream | null>(null);
  const wsMicSourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const wsProcessorRef = useRef<ScriptProcessorNode | null>(null);
  const wsWorkletNodeRef = useRef<AudioWorkletNode | null>(null);
  const wsSilentSinkRef = useRef<GainNode | null>(null);
  const wsGainRef = useRef<GainNode | null>(null);
  const wsNextPlayTimeRef = useRef<number>(0);

  const speakerMutedRef = useRef(speakerMuted);
  const speakerVolumeRef = useRef(speakerVolume);
  useEffect(() => {
    speakerMutedRef.current = speakerMuted;
    speakerVolumeRef.current = speakerVolume;
    attachedElementsRef.current.forEach((el) => {
      el.muted = speakerMuted;
      el.volume = speakerVolume;
    });
    if (wsGainRef.current) {
      wsGainRef.current.gain.value = speakerMuted ? 0 : speakerVolume;
    }
  }, [speakerMuted, speakerVolume]);

  const [prevInitialAgent, setPrevInitialAgent] = useState<string | null | undefined>(initialAgent);
  if (initialAgent !== prevInitialAgent) {
    setPrevInitialAgent(initialAgent);
    if (initialAgent) {
      setChosenAgent(initialAgent);
      const found = agents.find((a) => a.name === initialAgent);
      if (found) setTransport(found.spec.transports.default);
    }
  }

  const selectedAgent =
    session || connecting
      ? chosenAgent
      : agents.some((a) => a.name === chosenAgent)
        ? chosenAgent
        : agents[0]?.name || "";

  useEffect(() => {
    onSelectedAgentChange?.(selectedAgent);
  }, [selectedAgent, onSelectedAgentChange]);

  // Latest handleDisconnect without re-running the agent-selection effect on every render.
  const handleDisconnectRef = useRef<() => Promise<void>>(async () => {});
  useEffect(() => {
    handleDisconnectRef.current = handleDisconnect;
  });

  useEffect(() => {
    if (!initialAgent) return;
    if ((connected || session !== null) && initialAgent !== session?.agentName) {
      void handleDisconnectRef.current();
    }
    onConsumeInitialAgent?.();
  }, [initialAgent, onConsumeInitialAgent, session, connected]);

  useEffect(() => {
    onActiveCallChange?.(connected || session !== null);
    return () => onActiveCallChange?.(false);
  }, [connected, session, onActiveCallChange]);

  useEffect(() => {
    if (consoleRef.current) {
      consoleRef.current.scrollTop = consoleRef.current.scrollHeight;
    }
  }, [logs]);

  const refreshDevices = useCallback(async () => {
    const res = await enumerateAudioDevices();
    if (!res) return;
    setMicDevices(res.mics);
    setSpeakerDevices(res.speakers);
  }, []);

  useEffect(() => {
    let active = true;
    const sync = () => {
      void enumerateAudioDevices().then((res) => {
        if (!active || !res) return;
        setMicDevices(res.mics);
        setSpeakerDevices(res.speakers);
      });
    };
    sync();
    const md = navigator.mediaDevices;
    if (!md?.addEventListener) {
      return () => {
        active = false;
      };
    }
    md.addEventListener("devicechange", sync);
    return () => {
      active = false;
      md.removeEventListener("devicechange", sync);
    };
  }, []);

  const [prevConnected, setPrevConnected] = useState(connected);
  if (connected !== prevConnected) {
    setPrevConnected(connected);
    setElapsedSec(0);
  }

  useEffect(() => {
    if (!connected) return;
    const startedAt = Date.now();
    const id = setInterval(() => {
      setElapsedSec(Math.floor((Date.now() - startedAt) / 1000));
    }, 1000);
    return () => clearInterval(id);
  }, [connected]);

  const ensureAudioContext = useCallback(async (): Promise<AudioContext> => {
    if (!audioCtxRef.current || audioCtxRef.current.state === "closed") {
      const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const ctx = new Ctx();
      audioCtxRef.current = ctx;

      const micAnalyser = ctx.createAnalyser();
      micAnalyser.fftSize = 128;
      micAnalyser.smoothingTimeConstant = 0.72;
      micAnalyserRef.current = micAnalyser;

      const wsAgentAnalyser = ctx.createAnalyser();
      wsAgentAnalyser.fftSize = 128;
      wsAgentAnalyser.smoothingTimeConstant = 0.72;
      wsAgentAnalyserRef.current = wsAgentAnalyser;
      agentAnalyserRef.current = wsAgentAnalyser;

      const wsGain = ctx.createGain();
      wsGain.gain.value = speakerMutedRef.current ? 0 : speakerVolumeRef.current;
      wsGain.connect(wsAgentAnalyser);
      wsAgentAnalyser.connect(ctx.destination);
      wsGainRef.current = wsGain;
    }
    if (audioCtxRef.current.state === "suspended") {
      await audioCtxRef.current.resume().catch(() => {});
    }
    return audioCtxRef.current;
  }, []);

  const attachMicMeter = useCallback(
    async (track: MediaStreamTrack | null) => {
      try {
        micSourceRef.current?.disconnect();
        micSourceRef.current = null;
        if (!track) return;
        const ctx = await ensureAudioContext();
        if (!micAnalyserRef.current) return;
        const stream = new MediaStream([track]);
        const src = ctx.createMediaStreamSource(stream);
        src.connect(micAnalyserRef.current);
        micSourceRef.current = src;
      } catch {
        // Metering is best-effort
      }
    },
    [ensureAudioContext]
  );

  const attachAgentMeter = useCallback(
    async (track: MediaStreamTrack | null) => {
      try {
        agentSourceRef.current?.disconnect();
        agentSourceRef.current = null;
        remoteAgentAnalyserRef.current?.disconnect();
        remoteAgentAnalyserRef.current = null;
        if (!track) {
          // Restore WS/telephony analyser so switching transports never breaks agent metering.
          agentAnalyserRef.current = wsAgentAnalyserRef.current;
          return;
        }
        const ctx = await ensureAudioContext();
        const stream = new MediaStream([track]);
        const src = ctx.createMediaStreamSource(stream);
        // Connect ONLY to remote analyser (do not double-route to destination; <audio> plays WebRTC audio)
        const meterOnly = ctx.createAnalyser();
        meterOnly.fftSize = 128;
        meterOnly.smoothingTimeConstant = 0.72;
        src.connect(meterOnly);
        remoteAgentAnalyserRef.current = meterOnly;
        agentAnalyserRef.current = meterOnly;
        agentSourceRef.current = src;
      } catch {
        // Metering is best-effort
      }
    },
    [ensureAudioContext]
  );

  const log = useCallback((message: string) => {
    const now = new Date();
    const time = `${now.toTimeString().slice(0, 8)}.${String(now.getMilliseconds()).padStart(3, "0")}`;
    const id = ++logSeqRef.current;
    setLogs((prev) => [...prev.slice(-120), { id, time, message }]);
  }, []);

  // End the call here when the agent finishes or the session is stopped elsewhere (Sessions
  // page, API, max duration). Without this the page kept showing "Live" in an empty room.
  // Reads this one session by id (not a scan of the agent's newest sessions, which misses it
  // on a busy agent), on a chained timeout so a slow response never overlaps the next check.
  useEffect(() => {
    if (!connected || !session) return;
    const { sessionId } = session;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let controller: AbortController | null = null;

    const check = async () => {
      timer = null;
      if (cancelled) return;
      controller = new AbortController();
      try {
        const rec = await api.getSession(sessionId, controller.signal);
        if (cancelled) return;
        if (rec.status !== "active") {
          // Already over on the server: hang up locally without a redundant stop call.
          stoppedIdsRef.current.add(sessionId);
          log(`Session ended by the agent or control plane (status: ${rec.status})`);
          void handleDisconnectRef.current();
          return;
        }
      } catch {
        // Transient API errors (and a 404 during a gateway rollout): keep the call, retry.
      }
      if (!cancelled) timer = setTimeout(() => void check(), SESSION_END_CHECK_MS);
    };

    timer = setTimeout(() => void check(), SESSION_END_CHECK_MS);
    return () => {
      cancelled = true;
      if (timer !== null) clearTimeout(timer);
      controller?.abort();
    };
  }, [connected, session, log]);

  const stopSmallWebRtc = useCallback(() => {
    micGenRef.current += 1;
    if (dcRef.current) {
      dcRef.current.close();
      dcRef.current = null;
    }
    swTransceiverRef.current = null;
    if (pcRef.current) {
      pcRef.current.close();
      pcRef.current = null;
    }
    if (swMicStreamRef.current) {
      swMicStreamRef.current.getTracks().forEach((t) => t.stop());
      swMicStreamRef.current = null;
    }
    void attachMicMeter(null);
  }, [attachMicMeter]);

  const stopWsMic = useCallback(() => {
    micGenRef.current += 1;
    if (wsWorkletNodeRef.current) {
      wsWorkletNodeRef.current.port.onmessage = null;
      wsWorkletNodeRef.current.disconnect();
      wsWorkletNodeRef.current = null;
    }
    if (wsProcessorRef.current) {
      wsProcessorRef.current.disconnect();
      wsProcessorRef.current.onaudioprocess = null;
      wsProcessorRef.current = null;
    }
    if (wsMicSourceRef.current) {
      wsMicSourceRef.current.disconnect();
      wsMicSourceRef.current = null;
    }
    if (wsSilentSinkRef.current) {
      wsSilentSinkRef.current.disconnect();
      wsSilentSinkRef.current = null;
    }
    if (wsMicStreamRef.current) {
      wsMicStreamRef.current.getTracks().forEach((t) => t.stop());
      wsMicStreamRef.current = null;
    }
    void attachMicMeter(null);
  }, [attachMicMeter]);

  const clearAudioElements = useCallback(() => {
    attachedElementsRef.current.forEach((el) => {
      el.pause();
      el.remove();
    });
    attachedElementsRef.current.clear();
    if (audioContainerRef.current) {
      audioContainerRef.current.innerHTML = "";
    }
    void attachMicMeter(null);
    void attachAgentMeter(null);
  }, [attachAgentMeter, attachMicMeter]);

  const attachRemoteAudioTrack = useCallback(
    (track: RemoteTrack) => {
      if (track.kind !== Track.Kind.Audio || !audioContainerRef.current) return;
      const key = track.sid || track.mediaStreamTrack?.id || "remote-audio";
      if (attachedElementsRef.current.has(key)) return;

      const el = track.attach();
      el.autoplay = true;
      el.muted = speakerMutedRef.current;
      el.volume = speakerVolumeRef.current;
      el.setAttribute("playsinline", "true");
      if (
        selectedSpeakerId &&
        "setSinkId" in el &&
        typeof (el as HTMLAudioElement & { setSinkId?: (id: string) => Promise<void> }).setSinkId ===
          "function"
      ) {
        void (el as HTMLAudioElement & { setSinkId: (id: string) => Promise<void> })
          .setSinkId(selectedSpeakerId)
          .catch(() => {});
      }
      audioContainerRef.current.appendChild(el);
      attachedElementsRef.current.set(key, el);

      el.play().catch(() => {
        setAudioBlocked(true);
      });

      if (track.mediaStreamTrack) {
        void attachAgentMeter(track.mediaStreamTrack);
      }
      log(`Agent audio output attached (${track.sid || "agent-voice"})`);
    },
    [attachAgentMeter, log, selectedSpeakerId]
  );

  const playWsPcm16 = useCallback(
    async (arrayBuf: ArrayBuffer, sampleRate = 16000) => {
      const int16 = new Int16Array(arrayBuf);
      if (int16.length === 0) return;
      const ctx = await ensureAudioContext();
      if (!wsGainRef.current) return;
      agentAnalyserRef.current = wsAgentAnalyserRef.current;
      const float32 = new Float32Array(int16.length);
      for (let i = 0; i < int16.length; i++) {
        float32[i] = int16[i] / 32768;
      }
      const audioBuffer = ctx.createBuffer(1, float32.length, sampleRate);
      audioBuffer.getChannelData(0).set(float32);
      const src = ctx.createBufferSource();
      src.buffer = audioBuffer;
      src.connect(wsGainRef.current);
      const now = ctx.currentTime;
      const startAt = Math.max(now + 0.01, wsNextPlayTimeRef.current);
      src.start(startAt);
      wsNextPlayTimeRef.current = startAt + audioBuffer.duration;
    },
    [ensureAudioContext]
  );

  const stopBackendSession = useCallback(
    async (sessionId: string, useKeepalive = false) => {
      if (stoppedIdsRef.current.has(sessionId)) return;
      stoppedIdsRef.current.add(sessionId);
      if (useKeepalive) {
        api.stopSessionKeepalive(sessionId);
        return;
      }
      try {
        await api.stopSession(sessionId);
        log(`Stopped session ${sessionId.slice(0, 12)} and released pod`);
      } catch (err) {
        log(`Warning: failed to stop session ${sessionId.slice(0, 12)}: ${String(err)}`);
      }
    },
    [log]
  );

  // Auto-stop pod if user switches tabs or closes browser
  useEffect(() => {
    const handleBeforeUnload = () => {
      const active = sessionRef.current;
      if (active) {
        api.stopSessionKeepalive(active.sessionId);
      }
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => {
      connectGenRef.current += 1;
      window.removeEventListener("beforeunload", handleBeforeUnload);
      stopWsMic();
      stopSmallWebRtc();
      clearAudioElements();
      if (roomRef.current) {
        void roomRef.current.disconnect();
        roomRef.current = null;
      }
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
      const active = sessionRef.current;
      if (active) {
        sessionRef.current = null;
        void stopBackendSession(active.sessionId, true);
      }
      if (audioCtxRef.current && audioCtxRef.current.state !== "closed") {
        void audioCtxRef.current.close().catch(() => {});
        audioCtxRef.current = null;
        micAnalyserRef.current = null;
        wsAgentAnalyserRef.current = null;
        remoteAgentAnalyserRef.current = null;
        agentAnalyserRef.current = null;
        wsGainRef.current = null;
      }
    };
  }, [clearAudioElements, stopBackendSession, stopSmallWebRtc, stopWsMic]);

  const enableLiveKitMic = useCallback(
    async (room: Room, enable: boolean) => {
      try {
        const opts: AudioCaptureOptions = {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          ...(selectedMicId ? { deviceId: selectedMicId } : {})
        };
        const pub = await room.localParticipant.setMicrophoneEnabled(enable, opts);
        if (roomRef.current !== room) return;
        setMicEnabled(enable);
        if (enable) {
          void refreshDevices();
          const localTrack = pub?.track as LocalTrack | undefined;
          if (localTrack?.mediaStreamTrack) {
            void attachMicMeter(localTrack.mediaStreamTrack);
          }
          log("Microphone enabled and streaming to LiveKit");
        } else {
          void attachMicMeter(null);
          log("Microphone muted");
        }
      } catch (err) {
        if (roomRef.current !== room) return;
        setMicEnabled(false);
        log(`Microphone error (check browser permission / HTTPS or localhost): ${String(err)}`);
      }
    },
    [attachMicMeter, log, refreshDevices, selectedMicId]
  );

  // Never overwrite a live stream reference: stop whatever is there first.
  const claimWsMicStream = useCallback((stream: MediaStream) => {
    const prev = wsMicStreamRef.current;
    if (prev && prev !== stream) prev.getTracks().forEach((t) => t.stop());
    wsMicStreamRef.current = stream;
  }, []);
  const claimSwMicStream = useCallback((stream: MediaStream) => {
    const prev = swMicStreamRef.current;
    if (prev && prev !== stream) prev.getTracks().forEach((t) => t.stop());
    swMicStreamRef.current = stream;
  }, []);

  const attachPcmMicGraph = useCallback(
    async (
      ctx: AudioContext,
      stream: MediaStream,
      bufferSize: number,
      onSamples: (input: Float32Array) => void
    ) => {
      const src = ctx.createMediaStreamSource(stream);
      const silentSink = ctx.createGain();
      silentSink.gain.value = 0;
      wsMicSourceRef.current = src;
      wsSilentSinkRef.current = silentSink;

      const workletReady = await ensurePcmCaptureWorklet(ctx);
      if (workletReady && wsMicStreamRef.current === stream) {
        const workletNode = new AudioWorkletNode(ctx, "voiceplane-pcm-capture");
        workletNode.port.onmessage = (ev: MessageEvent<Float32Array>) => {
          if (ev.data instanceof Float32Array) {
            onSamples(ev.data);
          }
        };
        src.connect(workletNode);
        workletNode.connect(silentSink);
        silentSink.connect(ctx.destination);
        wsWorkletNodeRef.current = workletNode;
        return;
      }
      if (wsMicStreamRef.current !== stream) {
        src.disconnect();
        silentSink.disconnect();
        return;
      }
      const proc = ctx.createScriptProcessor(bufferSize, 1, 1);
      proc.onaudioprocess = (ev) => {
        onSamples(ev.inputBuffer.getChannelData(0));
      };
      src.connect(proc);
      proc.connect(silentSink);
      silentSink.connect(ctx.destination);
      wsProcessorRef.current = proc;
    },
    []
  );

  const toggleWsMic = useCallback(
    async (enable: boolean, deviceIdOverride?: string) => {
      if (!enable) {
        stopWsMic();
        setMicEnabled(false);
        log("WebSocket microphone muted");
        return;
      }
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;
      stopWsMic();
      // Captured after our own stopWsMic(): any later stop/enable makes this call stale.
      const gen = micGenRef.current;
      const isStaleMic = () => gen !== micGenRef.current;
      const effectiveMicId = deviceIdOverride !== undefined ? deviceIdOverride : selectedMicId;
      let stream: MediaStream | null = null;
      try {
        const ctx = await ensureAudioContext();
        if (isStaleMic()) return;
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
            ...(effectiveMicId ? { deviceId: { exact: effectiveMicId } } : {})
          }
        });
        if (isStaleMic() || !wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        claimWsMicStream(stream);
        void refreshDevices();
        const micTrack = stream.getAudioTracks()[0];
        if (micTrack) void attachMicMeter(micTrack);

        await attachPcmMicGraph(ctx, stream, 4096, (input) => {
          const ws = wsRef.current;
          if (!ws || ws.readyState !== WebSocket.OPEN) return;
          const pcm16 = downsampleToInt16(input, ctx.sampleRate, 16000);
          ws.send(pcm16.buffer as ArrayBuffer);
        });
        // A newer stop already tore down this stream (it was in wsMicStreamRef).
        if (isStaleMic()) return;
        setMicEnabled(true);
        log("Microphone streaming 16kHz PCM audio over WebSocket");
      } catch (err) {
        if (isStaleMic()) {
          stream?.getTracks().forEach((t) => t.stop());
          return;
        }
        stopWsMic();
        setMicEnabled(false);
        log(`Microphone error: ${String(err)}`);
      }
    },
    [
      attachMicMeter,
      attachPcmMicGraph,
      claimWsMicStream,
      ensureAudioContext,
      log,
      refreshDevices,
      selectedMicId,
      stopWsMic
    ]
  );

  const toggleTelephonyMic = useCallback(
    async (enable: boolean, carrierOverride?: TelephonyProviderName, deviceIdOverride?: string) => {
      const carrier = carrierOverride ?? telephonyCarrier;
      if (!enable) {
        stopWsMic();
        setMicEnabled(false);
        log(`Telephony (${carrier}) microphone muted`);
        return;
      }
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return;
      stopWsMic();
      // Captured after our own stopWsMic(): any later stop/enable makes this call stale.
      const gen = micGenRef.current;
      const isStaleMic = () => gen !== micGenRef.current;
      const effectiveMicId = deviceIdOverride !== undefined ? deviceIdOverride : selectedMicId;
      let stream: MediaStream | null = null;
      try {
        const ctx = await ensureAudioContext();
        if (isStaleMic()) return;
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
            ...(effectiveMicId ? { deviceId: { exact: effectiveMicId } } : {})
          }
        });
        if (isStaleMic() || !wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        claimWsMicStream(stream);
        void refreshDevices();
        const micTrack = stream.getAudioTracks()[0];
        if (micTrack) void attachMicMeter(micTrack);

        await attachPcmMicGraph(ctx, stream, 2048, (input) => {
          const ws = wsRef.current;
          if (!ws || ws.readyState !== WebSocket.OPEN) return;
          const seq = ++telephonyChunkSeqRef.current;
          const streamId = telephonyStreamIdRef.current || `pg-${carrier}`;

          if (carrier === "vonage") {
            const pcm16 = downsampleToInt16(input, ctx.sampleRate, 16000);
            ws.send(pcm16.buffer as ArrayBuffer);
            return;
          }
          if (carrier === "jambonz") {
            const pcm16 = downsampleToInt16(input, ctx.sampleRate, 8000);
            ws.send(pcm16.buffer as ArrayBuffer);
            return;
          }
          const pcm8k = downsampleToInt16(input, ctx.sampleRate, 8000);
          const mulaw = pcm16ToMulawBytes(pcm8k);
          if (carrier === "genesys") {
            ws.send(mulaw.buffer as ArrayBuffer);
            return;
          }
          const payload = uint8ArrayToBase64(mulaw);
          if (carrier === "telnyx") {
            ws.send(
              JSON.stringify({
                event: "media",
                stream_id: streamId,
                media: { track: "inbound", chunk: String(seq), payload }
              })
            );
          } else if (carrier === "plivo") {
            ws.send(
              JSON.stringify({
                event: "media",
                streamId,
                media: { track: "inbound", timestamp: String(Date.now()), payload }
              })
            );
          } else if (carrier === "exotel") {
            ws.send(
              JSON.stringify({
                event: "media",
                stream_sid: streamId,
                media: { chunk: seq, timestamp: String(Date.now()), payload }
              })
            );
          } else {
            ws.send(
              JSON.stringify({
                event: "media",
                streamSid: streamId,
                media: {
                  track: "inbound",
                  chunk: String(seq),
                  timestamp: String(Date.now()),
                  payload
                }
              })
            );
          }
        });
        // A newer stop already tore down this stream (it was in wsMicStreamRef).
        if (isStaleMic()) return;
        setMicEnabled(true);
        log(
          carrier === "vonage"
            ? "Microphone streaming 16kHz L16 PCM to Vonage Media Stream"
            : carrier === "jambonz"
              ? "Microphone streaming 8kHz L16 PCM to Jambonz Media Stream"
              : `Microphone streaming 8kHz G.711 μ-law frames (${carrier})`
        );
      } catch (err) {
        if (isStaleMic()) {
          stream?.getTracks().forEach((t) => t.stop());
          return;
        }
        stopWsMic();
        setMicEnabled(false);
        log(`Microphone error: ${String(err)}`);
      }
    },
    [
      attachMicMeter,
      attachPcmMicGraph,
      claimWsMicStream,
      ensureAudioContext,
      log,
      refreshDevices,
      selectedMicId,
      stopWsMic,
      telephonyCarrier
    ]
  );

  async function handleConnect() {
    if (!selectedAgent || isAllOrgs) return;
    const gen = ++connectGenRef.current;
    const isStale = () => gen !== connectGenRef.current;
    const targetAgent = agents.find((a) => a.name === selectedAgent);
    const targetNs = targetAgent?.namespace || activeNamespace;

    setLogs([]);
    setClaimMs(null);
    setAudioBlocked(false);
    setConnecting(true);

    // Unlock browser AudioContext immediately inside user click gesture
    await ensureAudioContext();
    if (isStale()) return;

    const t0 = performance.now();

    // Browser Telephony Carrier Simulator (/v1/public/{agent}/telephony/{carrier}/webhook -> /ws/{carrier})
    if (transport === "telephony") {
      log(`Fetching ${telephonyCarrier} webhook for '${selectedAgent}' (ns:${targetNs})`);
      try {
        const wh = await api.previewTelephonyWebhook(selectedAgent, telephonyCarrier, targetNs);
        if (isStale()) return;
        const match = wh.body.match(/(wss?:\/\/[^\s"'<>]+)/);
        if (!match) {
          throw new Error(`No WebSocket URL found in ${telephonyCarrier} webhook payload`);
        }
        const rawWsUrl = match[1].replace(/&amp;/g, "&");
        const parsedUrl = new URL(rawWsUrl);
        const sameOriginWs = `${window.location.protocol === "https:" ? "wss:" : "ws:"}//${window.location.host}${parsedUrl.pathname}${parsedUrl.search}`;
        setClaimMs(Math.round(performance.now() - t0));

        const ws = new WebSocket(sameOriginWs);
        ws.binaryType = "arraybuffer";
        wsRef.current = ws;
        wsNextPlayTimeRef.current = 0;
        const streamId = `pg-${telephonyCarrier}-${Date.now().toString(36)}`;
        telephonyStreamIdRef.current = streamId;
        telephonyChunkSeqRef.current = 0;
        genesysSeqRef.current = 0;

        // Handlers ignore a socket that is no longer the current one, so a late event from an
        // old call can't touch (or disconnect) the current call.
        ws.onopen = () => {
          if (wsRef.current !== ws || isStale()) {
            ws.close();
            return;
          }
          log(`Connected to /ws/${telephonyCarrier} as simulated carrier`);
          setConnected(true);
          setConnecting(false);
          if (telephonyCarrier === "twilio") {
            ws.send(JSON.stringify({ event: "connected" }));
            ws.send(
              JSON.stringify({
                event: "start",
                streamSid: streamId,
                start: {
                  streamSid: streamId,
                  callSid: `CA-${streamId}`,
                  customParameters: {
                    _pipecatCloudServiceHost: `${selectedAgent}.${targetNs}`,
                    agent: selectedAgent,
                    namespace: targetNs
                  }
                }
              })
            );
          } else if (telephonyCarrier === "telnyx") {
            const cs = btoa(JSON.stringify({ agent: selectedAgent }));
            ws.send(
              JSON.stringify({
                event: "start",
                stream_id: streamId,
                start: { call_control_id: `cc-${streamId}`, client_state: cs }
              })
            );
          } else if (telephonyCarrier === "plivo") {
            ws.send(
              JSON.stringify({
                event: "start",
                start: {
                  streamId,
                  callId: `plv-${streamId}`,
                  extra_headers: { agent: selectedAgent }
                }
              })
            );
          } else if (telephonyCarrier === "exotel") {
            ws.send(
              JSON.stringify({
                event: "start",
                start: {
                  stream_sid: streamId,
                  call_sid: `exo-${streamId}`,
                  custom_parameters: { agent: selectedAgent }
                }
              })
            );
          } else if (telephonyCarrier === "vonage") {
            ws.send(
              JSON.stringify({
                event: "websocket:connected",
                "content-type": "audio/l16;rate=16000",
                call_uuid: `von-${streamId}`,
                headers: { agent: selectedAgent }
              })
            );
          } else if (telephonyCarrier === "jambonz") {
            ws.send(
              JSON.stringify({
                type: "session:new",
                call_sid: `jmb-${streamId}`,
                customerData: { agent: selectedAgent }
              })
            );
          } else if (telephonyCarrier === "genesys") {
            genesysSeqRef.current = 1;
            ws.send(
              JSON.stringify({
                version: "2",
                type: "open",
                id: streamId,
                seq: genesysSeqRef.current,
                parameters: {
                  conversationId: `conv-${streamId}`,
                  customParameters: {
                    _pipecatCloudServiceHost: `${selectedAgent}.${targetNs}`,
                    agent: selectedAgent,
                    namespace: targetNs
                  },
                  media: [
                    { type: "audio", format: "PCMU", channels: ["external"], rate: 8000 }
                  ]
                }
              })
            );
          }
          log(`Sent ${telephonyCarrier} start handshake (stream=${streamId})`);
          if (autoEnableMic) {
            void toggleTelephonyMic(true, telephonyCarrier);
          }
        };

        ws.onmessage = (ev) => {
          if (wsRef.current !== ws) return;
          if (ev.data instanceof ArrayBuffer) {
            if (telephonyCarrier === "genesys") {
              void playWsPcm16(mulawBytesToPcm16Buffer(new Uint8Array(ev.data)), 8000);
            } else {
              void playWsPcm16(ev.data, telephonyCarrier === "vonage" ? 16000 : 8000);
            }
            log(`← Received ${ev.data.byteLength}B binary ${telephonyCarrier} audio`);
            return;
          }
          const txt = String(ev.data);
          try {
            const parsed = JSON.parse(txt) as Record<string, unknown>;
            const media = parsed.media as { payload?: string } | undefined;
            if (
              (parsed.event === "media" || parsed.event === "playAudio") &&
              typeof media?.payload === "string"
            ) {
              const ulaw = base64ToUint8Array(media.payload);
              void playWsPcm16(mulawBytesToPcm16Buffer(ulaw), 8000);
              log(`← Played ${ulaw.length}B μ-law audio frame (${String(parsed.event)})`);
              return;
            }
          } catch {
            // fall through to log
          }
          log(`← ${txt}`);
        };

        ws.onclose = () => {
          if (wsRef.current !== ws) return;
          wsRef.current = null;
          log(`Telephony (${telephonyCarrier}) WebSocket closed`);
          stopWsMic();
          setConnected(false);
          setConnecting(false);
          setMicEnabled(false);
          onRefresh();
        };
        // `connecting` stays true until onopen/onclose: there is no session yet to show
        // Hang Up, and a second Connect click would claim a second pod.
        onRefresh();
      } catch (err) {
        if (isStale()) return;
        log(`Telephony error: ${String(err)}`);
        setConnecting(false);
      }
      return;
    }

    log(`Calling POST /v1/public/${selectedAgent}/start (${transport}, ns:${targetNs})`);
    let started: StartSessionResponse | null = null;
    let localRoom: Room | null = null;
    let localPc: RTCPeerConnection | null = null;
    let localWs: WebSocket | null = null;
    try {
      const extra: Record<string, unknown> = {};
      if (transport === "sip") {
        if (sipDomain.trim()) extra.sipDomain = sipDomain.trim();
        if (sipUser.trim()) extra.sipUser = sipUser.trim();
        if (sipDialoutUri.trim()) extra.sipDialoutUri = sipDialoutUri.trim();
      } else if (transport === "moq") {
        if (moqRelayUrl.trim()) extra.moqRelayUrl = moqRelayUrl.trim();
      } else if (transport === "smallwebrtc" && customIceUrl.trim()) {
        const urls = customIceUrl
          .split(",")
          .map((u) => u.trim())
          .filter(Boolean);
        if (urls.length > 0) {
          const entry: Record<string, unknown> = { urls };
          if (customTurnUser.trim()) entry.username = customTurnUser.trim();
          if (customTurnCred.trim()) entry.credential = customTurnCred.trim();
          extra.iceServers = [entry];
        }
      }
      const startResp = await api.startSession(
        selectedAgent,
        transport,
        { source: "dashboard-playground" },
        targetNs,
        extra
      );
      if (isStale()) {
        void stopBackendSession(startResp.sessionId);
        return;
      }
      setClaimMs(Math.round(performance.now() - t0));
      started = startResp;
      sessionRef.current = startResp;
      setSession(startResp);
      log(`Pod claimed: ${startResp.podName} (rev:${startResp.revision.slice(0, 7)})`);

      if (transport === "livekit" && startResp.livekitUrl && startResp.livekitToken) {
        const room = new Room({
          adaptiveStream: true,
          dynacast: true
        });
        localRoom = room;
        roomRef.current = room;

        room.on(RoomEvent.TrackSubscribed, (track) => {
          if (roomRef.current !== room || isStale()) return;
          attachRemoteAudioTrack(track);
        });
        room.on(RoomEvent.TrackUnsubscribed, (track) => {
          if (roomRef.current !== room || isStale()) return;
          const key = track.sid || track.mediaStreamTrack?.id || "remote-audio";
          const el = attachedElementsRef.current.get(key);
          if (el) {
            el.pause();
            el.remove();
            attachedElementsRef.current.delete(key);
          }
          track.detach();
        });
        room.on(RoomEvent.AudioPlaybackStatusChanged, () => {
          if (roomRef.current !== room || isStale()) return;
          setAudioBlocked(!room.canPlaybackAudio);
        });
        room.on(RoomEvent.ParticipantConnected, (p) => {
          if (roomRef.current !== room || isStale()) return;
          log(`Participant joined: ${p.identity}`);
        });
        room.on(RoomEvent.DataReceived, (payload) => {
          if (roomRef.current !== room || isStale()) return;
          const decoded = new TextDecoder().decode(payload);
          try {
            const parsed = JSON.parse(decoded) as Record<string, unknown>;
            if (typeof parsed.message === "string") {
              log(`Agent: ${parsed.message}`);
            } else {
              log(`Agent data: ${decoded}`);
            }
          } catch {
            log(`Agent data: ${decoded}`);
          }
        });
        room.on(RoomEvent.Disconnected, () => {
          if (roomRef.current !== room || isStale()) return;
          roomRef.current = null;
          log("Disconnected from LiveKit room");
          setConnected(false);
          setMicEnabled(false);
          setAudioBlocked(false);
          clearAudioElements();
          const current = sessionRef.current;
          if (current && current.sessionId === startResp.sessionId) {
            sessionRef.current = null;
            setSession(null);
            void stopBackendSession(current.sessionId).then(() => onRefresh());
          }
        });

        await room.connect(startResp.livekitUrl, startResp.livekitToken);
        if (isStale() || roomRef.current !== room) {
          await room.disconnect().catch(() => {});
          if (roomRef.current === room) roomRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        log(`LiveKit connected to room '${startResp.roomName}'`);

        // Unlock browser audio playback immediately
        try {
          await room.startAudio();
          if (isStale() || roomRef.current !== room) {
            await room.disconnect().catch(() => {});
            if (roomRef.current === room) roomRef.current = null;
            void stopBackendSession(startResp.sessionId);
            return;
          }
          setAudioBlocked(!room.canPlaybackAudio);
        } catch {
          if (isStale() || roomRef.current !== room) return;
          setAudioBlocked(true);
        }

        // Attach any remote audio tracks already present when joining
        room.remoteParticipants.forEach((participant) => {
          participant.trackPublications.forEach((pub) => {
            if (pub.track && pub.track.kind === Track.Kind.Audio) {
              attachRemoteAudioTrack(pub.track);
            }
          });
        });

        setConnected(true);
        if (autoEnableMic) {
          await enableLiveKitMic(room, true);
        }
      } else if (transport === "websocket" && startResp.wsUrl) {
        const resolvedWsUrl = resolveGatewayWsUrl(startResp.wsUrl);
        const ws = new WebSocket(resolvedWsUrl);
        ws.binaryType = "arraybuffer";
        localWs = ws;
        wsRef.current = ws;
        wsNextPlayTimeRef.current = 0;

        ws.onopen = () => {
          if (wsRef.current !== ws || isStale()) {
            ws.close();
            return;
          }
          log("WebSocket connected through Session Gateway proxy");
          setConnected(true);
          ws.send(JSON.stringify({ command: "ping_audio" }));
          if (autoEnableMic) {
            void toggleWsMic(true);
          }
        };
        ws.onmessage = (ev) => {
          if (wsRef.current !== ws || isStale()) return;
          if (ev.data instanceof ArrayBuffer) {
            void playWsPcm16(ev.data, 16000);
          } else {
            log(`← ${String(ev.data)}`);
          }
        };
        ws.onclose = () => {
          if (wsRef.current !== ws || isStale()) return;
          wsRef.current = null;
          log("WebSocket closed");
          stopWsMic();
          setConnected(false);
          setMicEnabled(false);
          const current = sessionRef.current;
          if (current && current.sessionId === startResp.sessionId) {
            sessionRef.current = null;
            setSession(null);
            void stopBackendSession(current.sessionId).then(() => onRefresh());
          }
        };
      } else if (transport === "smallwebrtc" && startResp.offerUrl) {
        const offerUrl = startResp.offerUrl;
        const pc = new RTCPeerConnection({
          iceServers: startResp.iceServers || [{ urls: ["stun:stun.l.google.com:19302"] }]
        });
        localPc = pc;
        pcRef.current = pc;

        let pcId = "";
        const pendingCandidates: Array<{
          candidate: string;
          sdp_mid: string;
          sdp_mline_index: number;
        }> = [];
        let remoteSet = false;

        const flushCandidates = async () => {
          if (isStale() || pcRef.current !== pc || !remoteSet || !pcId || pendingCandidates.length === 0) {
            return;
          }
          const batch = pendingCandidates.splice(0, pendingCandidates.length);
          try {
            await api.patchSmallWebRtcCandidates(
              offerUrl,
              { pc_id: pcId, candidates: batch },
              startResp.sessionToken
            );
          } catch (candErr) {
            if (!isStale() && pcRef.current === pc) {
              log(`ICE trickle note: ${String(candErr)}`);
            }
          }
        };

        pc.onicecandidate = (ev) => {
          if (isStale() || pcRef.current !== pc || !ev.candidate) return;
          pendingCandidates.push({
            candidate: ev.candidate.candidate,
            sdp_mid: ev.candidate.sdpMid ?? "0",
            sdp_mline_index: ev.candidate.sdpMLineIndex ?? 0
          });
          void flushCandidates();
        };

        pc.ontrack = (ev) => {
          if (isStale() || pcRef.current !== pc) return;
          if (ev.track.kind !== "audio" || !audioContainerRef.current) return;
          const stream = ev.streams[0] || new MediaStream([ev.track]);
          const el = document.createElement("audio");
          el.srcObject = stream;
          el.autoplay = true;
          el.muted = speakerMutedRef.current;
          el.volume = speakerVolumeRef.current;
          el.setAttribute("playsinline", "true");
          if (
            selectedSpeakerId &&
            "setSinkId" in el &&
            typeof (el as HTMLAudioElement & { setSinkId?: (id: string) => Promise<void> })
              .setSinkId === "function"
          ) {
            void (el as HTMLAudioElement & { setSinkId: (id: string) => Promise<void> })
              .setSinkId(selectedSpeakerId)
              .catch(() => {});
          }
          audioContainerRef.current.appendChild(el);
          attachedElementsRef.current.set("smallwebrtc-audio", el);
          el.play().catch(() => setAudioBlocked(true));
          void attachAgentMeter(ev.track);
          log("SmallWebRTC remote audio track attached");
        };

        pc.onconnectionstatechange = () => {
          if (pcRef.current !== pc || isStale()) return;
          log(`SmallWebRTC state: ${pc.connectionState}`);
          if (pc.connectionState === "connected") {
            setConnected(true);
          } else if (pc.connectionState === "disconnected") {
            setConnected(false);
          } else if (pc.connectionState === "failed" || pc.connectionState === "closed") {
            setConnected(false);
            setMicEnabled(false);
            clearAudioElements();
            const current = sessionRef.current;
            if (current && current.sessionId === startResp.sessionId) {
              sessionRef.current = null;
              setSession(null);
              stopSmallWebRtc();
              void stopBackendSession(current.sessionId).then(() => onRefresh());
            }
          }
        };

        // Open DataChannel for Pipecat app messages & ping_audio
        const dc = pc.createDataChannel("chat", { ordered: true });
        dcRef.current = dc;
        dc.onopen = () => {
          if (dcRef.current !== dc || isStale()) return;
          log("SmallWebRTC DataChannel open");
        };
        dc.onmessage = (ev) => {
          if (dcRef.current !== dc || isStale()) return;
          const text = String(ev.data);
          try {
            const parsed = JSON.parse(text) as Record<string, unknown>;
            log(`Agent: ${typeof parsed.message === "string" ? parsed.message : text}`);
          } catch {
            log(`Agent data: ${text}`);
          }
        };

        // Attach local microphone or bidirectional transceiver (so late mic enable works without renegotiation)
        if (autoEnableMic && navigator.mediaDevices?.getUserMedia) {
          const micGen = micGenRef.current;
          try {
            const stream = await navigator.mediaDevices.getUserMedia({
              audio: {
                echoCancellation: true,
                noiseSuppression: true,
                autoGainControl: true,
                ...(selectedMicId ? { deviceId: { exact: selectedMicId } } : {})
              }
            });
            // Hung up (or unmounted) while the permission prompt was open.
            if (isStale() || micGen !== micGenRef.current || pcRef.current !== pc) {
              stream.getTracks().forEach((t) => t.stop());
              pc.close();
              if (pcRef.current === pc) pcRef.current = null;
              void stopBackendSession(startResp.sessionId);
              return;
            }
            claimSwMicStream(stream);
            const micTrack = stream.getAudioTracks()[0];
            if (micTrack) {
              swTransceiverRef.current = pc.addTransceiver(micTrack, {
                direction: "sendrecv",
                streams: [stream]
              });
              void attachMicMeter(micTrack);
              setMicEnabled(true);
              void refreshDevices();
            } else {
              swTransceiverRef.current = pc.addTransceiver("audio", { direction: "sendrecv" });
            }
          } catch (micErr) {
            if (isStale() || pcRef.current !== pc) {
              pc.close();
              if (pcRef.current === pc) pcRef.current = null;
              void stopBackendSession(startResp.sessionId);
              return;
            }
            log(`Mic unavailable (${String(micErr)}); connecting with muted uplink`);
            swTransceiverRef.current = pc.addTransceiver("audio", { direction: "sendrecv" });
          }
        } else {
          swTransceiverRef.current = pc.addTransceiver("audio", { direction: "sendrecv" });
        }

        const offer = await pc.createOffer();
        if (isStale() || pcRef.current !== pc) {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        await pc.setLocalDescription(offer);
        if (isStale() || pcRef.current !== pc) {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        log(`Sending SmallWebRTC SDP offer to ${offerUrl}`);
        const answer = await api.sendSmallWebRtcOffer(
          offerUrl,
          {
            sdp: pc.localDescription?.sdp || offer.sdp || "",
            type: "offer"
          },
          startResp.sessionToken
        );
        if (isStale() || pcRef.current !== pc) {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        pcId = answer.pc_id || "";
        await pc.setRemoteDescription({ type: answer.type || "answer", sdp: answer.sdp });
        if (isStale() || pcRef.current !== pc) {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        remoteSet = true;
        await flushCandidates();
        if (isStale() || pcRef.current !== pc) {
          pc.close();
          if (pcRef.current === pc) pcRef.current = null;
          void stopBackendSession(startResp.sessionId);
          return;
        }
        log(`SmallWebRTC SDP answer accepted (pc_id=${pcId || "ok"})`);
        setConnected(true);
      } else if (transport === "daily" && startResp.dailyRoom) {
        log(`Daily room provisioned: ${startResp.dailyRoom}`);
        setConnected(true);
      } else if (transport === "sip") {
        log(
          `SIP session active: ${startResp.sipUri || "sip"} (${startResp.sipTransport || "udp"})`
        );
        setConnected(true);
      } else if (transport === "moq") {
        log(
          `MOQ session active: relay=${startResp.moqRelayUrl || "—"} ns=${startResp.moqNamespace || "—"}`
        );
        setConnected(true);
      }
      if (!isStale()) {
        onRefresh();
      }
    } catch (err) {
      if (isStale()) {
        // Call was superseded by a newer call or Hang Up — clean up only this call's own handles.
        if (localRoom) {
          await localRoom.disconnect().catch(() => {});
          if (roomRef.current === localRoom) roomRef.current = null;
        }
        if (localPc) {
          localPc.close();
          if (pcRef.current === localPc) pcRef.current = null;
        }
        if (localWs) {
          localWs.close();
          if (wsRef.current === localWs) wsRef.current = null;
        }
        if (started) {
          void stopBackendSession(started.sessionId);
        }
        return;
      }
      log(`Error: ${String(err)}`);
      stopWsMic();
      stopSmallWebRtc();
      clearAudioElements();
      if (roomRef.current) {
        await roomRef.current.disconnect().catch(() => {});
        roomRef.current = null;
      }
      if (wsRef.current) {
        wsRef.current.close();
        wsRef.current = null;
      }
      if (started) {
        if (sessionRef.current?.sessionId === started.sessionId) {
          sessionRef.current = null;
          setSession(null);
        }
        await stopBackendSession(started.sessionId);
        onRefresh();
      }
    } finally {
      if (!isStale()) {
        setConnecting(false);
      }
    }
  }

  async function handleToggleMic() {
    if (transport === "livekit" && roomRef.current) {
      await enableLiveKitMic(roomRef.current, !micEnabled);
    } else if (transport === "websocket") {
      await toggleWsMic(!micEnabled);
    } else if (transport === "telephony") {
      await toggleTelephonyMic(!micEnabled);
    } else if (transport === "smallwebrtc" && pcRef.current) {
      if (swMicStreamRef.current) {
        const next = !micEnabled;
        swMicStreamRef.current.getAudioTracks().forEach((t) => {
          t.enabled = next;
        });
        setMicEnabled(next);
        if (next) {
          const track = swMicStreamRef.current.getAudioTracks()[0] || null;
          void attachMicMeter(track);
        } else {
          void attachMicMeter(null);
        }
        log(next ? "SmallWebRTC microphone unmuted" : "SmallWebRTC microphone muted");
      } else if (!micEnabled && navigator.mediaDevices?.getUserMedia) {
        // `micEnabled` stays false until getUserMedia resolves, so a second click would pass the
        // check above and open a second stream.
        if (swMicPendingRef.current) return;
        swMicPendingRef.current = true;
        const pc = pcRef.current;
        const gen = micGenRef.current;
        const isStaleMic = () => gen !== micGenRef.current || pcRef.current !== pc;
        let stream: MediaStream | null = null;
        try {
          stream = await navigator.mediaDevices.getUserMedia({
            audio: {
              echoCancellation: true,
              noiseSuppression: true,
              autoGainControl: true,
              ...(selectedMicId ? { deviceId: { exact: selectedMicId } } : {})
            }
          });
          if (isStaleMic()) {
            stream.getTracks().forEach((t) => t.stop());
            return;
          }
          claimSwMicStream(stream);
          const micTrack = stream.getAudioTracks()[0];
          if (micTrack) {
            if (swTransceiverRef.current?.sender) {
              await swTransceiverRef.current.sender.replaceTrack(micTrack);
            } else {
              pc.addTrack(micTrack, stream);
            }
            if (isStaleMic()) return;
            void attachMicMeter(micTrack);
            setMicEnabled(true);
            void refreshDevices();
            log("SmallWebRTC microphone enabled and attached");
          }
        } catch (err) {
          if (isStaleMic()) {
            stream?.getTracks().forEach((t) => t.stop());
            return;
          }
          log(`SmallWebRTC microphone error: ${String(err)}`);
        } finally {
          swMicPendingRef.current = false;
        }
      }
    }
  }

  async function handleUnlockAudio() {
    await ensureAudioContext();
    if (roomRef.current) {
      await roomRef.current.startAudio().catch(() => {});
      setAudioBlocked(!roomRef.current.canPlaybackAudio);
    }
    attachedElementsRef.current.forEach((el) => {
      void el.play().catch(() => {});
    });
    log("Audio output enabled");
  }

  async function handleTestAudioChime() {
    await ensureAudioContext();
    if (transport === "livekit" && roomRef.current) {
      const payload = new TextEncoder().encode(JSON.stringify({ command: "ping_audio" }));
      await roomRef.current.localParticipant.publishData(payload, { reliable: true });
      log("Requested test chime from agent over LiveKit");
    } else if (transport === "websocket" && wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ command: "ping_audio" }));
      log("Requested test chime from agent over WebSocket");
    } else if (transport === "smallwebrtc" && dcRef.current?.readyState === "open") {
      dcRef.current.send(JSON.stringify({ command: "ping_audio" }));
      log("Requested test chime from agent over SmallWebRTC DataChannel");
    }
  }

  async function handleSwitchMicDevice(deviceId: string) {
    setSelectedMicId(deviceId);
    if (!connected) return;
    if (transport === "livekit" && roomRef.current) {
      await roomRef.current
        .switchActiveDevice("audioinput", deviceId || "default")
        .catch(() => {});
      log("Switched microphone device");
    } else if (
      transport === "smallwebrtc" &&
      micEnabled &&
      pcRef.current &&
      navigator.mediaDevices?.getUserMedia
    ) {
      const pc = pcRef.current;
      const gen = ++micGenRef.current;
      const isStaleMic = () => gen !== micGenRef.current || pcRef.current !== pc;
      let stream: MediaStream | null = null;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
            ...(deviceId ? { deviceId: { exact: deviceId } } : {})
          }
        });
        if (isStaleMic()) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        const micTrack = stream.getAudioTracks()[0];
        if (!micTrack) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        const sender =
          swTransceiverRef.current?.sender ??
          pc.getSenders().find((s) => s.track?.kind === "audio");
        if (sender) {
          await sender.replaceTrack(micTrack);
        } else {
          pc.addTrack(micTrack, stream);
        }
        if (isStaleMic()) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        claimSwMicStream(stream);
        void attachMicMeter(micTrack);
        log("Switched microphone device");
      } catch (err) {
        stream?.getTracks().forEach((t) => t.stop());
        if (!isStaleMic()) {
          log(`Microphone switch error: ${String(err)}`);
        }
      }
    } else if (transport === "websocket" && micEnabled && wsRef.current?.readyState === WebSocket.OPEN) {
      await toggleWsMic(true, deviceId);
      log("Switched microphone device");
    } else if (transport === "telephony" && micEnabled && wsRef.current?.readyState === WebSocket.OPEN) {
      await toggleTelephonyMic(true, telephonyCarrier, deviceId);
      log("Switched microphone device");
    }
  }

  async function handleSwitchSpeakerDevice(deviceId: string) {
    setSelectedSpeakerId(deviceId);
    if (connected && transport === "livekit" && roomRef.current && deviceId) {
      await roomRef.current.switchActiveDevice("audiooutput", deviceId).catch(() => {});
    }
    attachedElementsRef.current.forEach((el) => {
      if (
        deviceId &&
        "setSinkId" in el &&
        typeof (el as HTMLAudioElement & { setSinkId?: (id: string) => Promise<void> }).setSinkId ===
          "function"
      ) {
        void (el as HTMLAudioElement & { setSinkId: (id: string) => Promise<void> })
          .setSinkId(deviceId)
          .catch(() => {});
      }
    });
  }

  async function handleDisconnect() {
    connectGenRef.current += 1;
    const active = sessionRef.current || session;
    sessionRef.current = null;
    stopWsMic();
    stopSmallWebRtc();
    clearAudioElements();
    if (roomRef.current) {
      await roomRef.current.disconnect().catch(() => {});
      roomRef.current = null;
    }
    if (wsRef.current) {
      if (transport === "telephony" && wsRef.current.readyState === WebSocket.OPEN) {
        try {
          wsRef.current.send(
            JSON.stringify(
              telephonyCarrier === "genesys"
                ? {
                    version: "2",
                    type: "close",
                    id: telephonyStreamIdRef.current || "pg-genesys",
                    seq: ++genesysSeqRef.current
                  }
                : { event: "stop" }
            )
          );
        } catch {
          // ignore
        }
      }
      wsRef.current.close();
      wsRef.current = null;
    }
    if (active) {
      await stopBackendSession(active.sessionId);
    }
    setConnecting(false);
    setConnected(false);
    setMicEnabled(false);
    setAudioBlocked(false);
    setSession(null);
    onRefresh();
  }

  function sendWsMessage(e: React.FormEvent) {
    e.preventDefault();
    if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN || !wsInput.trim()) return;
    wsRef.current.send(wsInput);
    log(`→ ${wsInput}`);
    setWsInput("");
  }

  function sendTelephonyDtmf(digit: string) {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    if (telephonyCarrier === "jambonz") {
      ws.send(JSON.stringify({ type: "dtmf", dtmf: digit }));
    } else if (telephonyCarrier === "genesys") {
      ws.send(
        JSON.stringify({
          version: "2",
          type: "dtmf",
          id: telephonyStreamIdRef.current || "pg-genesys",
          seq: ++genesysSeqRef.current,
          parameters: { digit }
        })
      );
    } else {
      ws.send(JSON.stringify({ event: "dtmf", dtmf: { digit } }));
    }
    log(`→ Sent DTMF digit '${digit}' (${telephonyCarrier})`);
  }

  const hasActiveSession = connected || session !== null;
  const supportsBrowserAudio =
    transport === "livekit" ||
    transport === "smallwebrtc" ||
    transport === "websocket" ||
    transport === "telephony";

  return (
    <div className="space-y-6">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select a specific organization to launch a Voice Playground session."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      {audioBlocked && connected && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
          <div className="flex items-center gap-2 font-medium">
            <AlertTriangle className="h-4 w-4 shrink-0 text-amber-600" />
            Browser autoplay blocked audio playback. Click to unlock speaker output.
          </div>
          <button
            type="button"
            onClick={handleUnlockAudio}
            className="rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-amber-700"
          >
            Enable Audio Output
          </button>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Voice Playground</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Claim a pre-warmed pod and test real-time microphone input and speaker audio over
            LiveKit, Generic WebRTC / WHIP, WebSocket, Telephony, Daily, SIP, or MOQ.
          </p>
        </div>
        {connected ? (
          <span className="inline-flex items-center gap-2 rounded-full border border-emerald-200 bg-emerald-50 px-3.5 py-1.5 font-mono text-xs font-semibold text-emerald-700 tabular-nums">
            <span className="h-2 w-2 animate-pulse rounded-full bg-emerald-500" />
            Live · {formatElapsed(elapsedSec)}
          </span>
        ) : (
          <span className="inline-flex items-center gap-2 rounded-full border border-slate-200 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-500">
            <span className="h-2 w-2 rounded-full bg-slate-300" />
            Standby
          </span>
        )}
      </div>

      {/* 1/3 Session Controls + 2/3 Audio & Event Console */}
      <div className="grid grid-cols-1 items-stretch gap-6 lg:grid-cols-3">
        {/* Session Controls */}
        <div className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs">
          <div className="space-y-4">
            <h2 className="text-base font-semibold text-slate-900">Session Controls</h2>

            <div className="space-y-1.5 text-xs">
              <div className="flex items-center justify-between">
                <label htmlFor="pg-agent-select" className="font-semibold text-slate-700">
                  Target Agent
                </label>
                {agents.length === 0 && onNavigate && !isAllOrgs && (
                  <button
                    type="button"
                    onClick={() => onNavigate("agents", { openDeploy: true })}
                    className="inline-flex items-center gap-1 font-semibold text-indigo-600 hover:text-indigo-700"
                  >
                    <Plus className="h-3 w-3" /> Deploy Agent
                  </button>
                )}
              </div>
              <select
                id="pg-agent-select"
                value={selectedAgent}
                onChange={(e) => setChosenAgent(e.target.value)}
                disabled={hasActiveSession || isAllOrgs}
                className="w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900 disabled:bg-slate-100 disabled:text-slate-500"
              >
                {agents.length === 0 && <option value="">No agents deployed</option>}
                {agents.map((a) => (
                  <option key={`${a.namespace}/${a.name}`} value={a.name}>
                    {a.name} · {a.counts.warm} warm
                  </option>
                ))}
              </select>
            </div>

            {/* Clean Grouped Transport Picker (No orphan row, no 2-line wrapping) */}
            <div className="space-y-2 text-xs">
              <span className="block font-semibold text-slate-700">Transport</span>
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50/70 p-2">
                <div>
                  <div className="mb-1 px-1 text-[10px] font-semibold tracking-wider text-slate-400 uppercase">
                    WebRTC
                  </div>
                  <div className="grid grid-cols-3 gap-1.5">
                    {(
                      [
                        { id: "livekit", label: "LiveKit" },
                        { id: "smallwebrtc", label: "WebRTC" },
                        { id: "daily", label: "Daily" }
                      ] as const
                    ).map((t) => {
                      const active = transport === t.id;
                      return (
                        <button
                          key={t.id}
                          type="button"
                          disabled={hasActiveSession || isAllOrgs}
                          onClick={() => setTransport(t.id)}
                          className={`whitespace-nowrap rounded-lg border px-2 py-1.5 text-xs font-semibold transition disabled:opacity-50 ${
                            active
                              ? "border-indigo-600 bg-indigo-600 text-white shadow-2xs"
                              : "border-slate-200 bg-white text-slate-700 hover:border-slate-300 hover:text-slate-900"
                          }`}
                        >
                          {t.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
                <div>
                  <div className="mb-1 px-1 text-[10px] font-semibold tracking-wider text-slate-400 uppercase">
                    Streaming &amp; PSTN
                  </div>
                  <div className="grid grid-cols-4 gap-1.5">
                    {(
                      [
                        { id: "websocket", label: "WS" },
                        { id: "telephony", label: "PSTN" },
                        { id: "sip", label: "SIP" },
                        { id: "moq", label: "MOQ" }
                      ] as const
                    ).map((t) => {
                      const active = transport === t.id;
                      return (
                        <button
                          key={t.id}
                          type="button"
                          disabled={hasActiveSession || isAllOrgs}
                          onClick={() => setTransport(t.id)}
                          title={
                            t.id === "websocket"
                              ? "WebSocket PCM"
                              : t.id === "telephony"
                                ? "Telephony Carrier Simulator"
                                : t.label
                          }
                          className={`whitespace-nowrap rounded-lg border px-2 py-1.5 text-xs font-semibold transition disabled:opacity-50 ${
                            active
                              ? "border-indigo-600 bg-indigo-600 text-white shadow-2xs"
                              : "border-slate-200 bg-white text-slate-700 hover:border-slate-300 hover:text-slate-900"
                          }`}
                        >
                          {t.label}
                        </button>
                      );
                    })}
                  </div>
                </div>
              </div>
            </div>

            {transport === "smallwebrtc" && !hasActiveSession && (
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-xs">
                <div className="text-[11px] font-semibold text-slate-600">
                  Optional Custom STUN / TURN Override
                </div>
                <input
                  value={customIceUrl}
                  onChange={(e) => setCustomIceUrl(e.target.value)}
                  placeholder="stun:stun.cloudflare.com:3478 or turn:host:3478 (optional)"
                  className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
                {customIceUrl.toLowerCase().includes("turn:") ||
                customIceUrl.toLowerCase().includes("turns:") ? (
                  <div className="grid grid-cols-2 gap-2">
                    <input
                      value={customTurnUser}
                      onChange={(e) => setCustomTurnUser(e.target.value)}
                      placeholder="TURN username"
                      className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                    <input
                      type="password"
                      value={customTurnCred}
                      onChange={(e) => setCustomTurnCred(e.target.value)}
                      placeholder="TURN credential"
                      className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                  </div>
                ) : null}
              </div>
            )}

            {transport === "telephony" && (
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-xs">
                <label className="block">
                  <span className="text-[11px] font-semibold text-slate-600">
                    Simulated Carrier Protocol
                  </span>
                  <select
                    value={telephonyCarrier}
                    onChange={(e) => setTelephonyCarrier(e.target.value as TelephonyProviderName)}
                    disabled={hasActiveSession}
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none disabled:bg-slate-100"
                  >
                    {TELEPHONY_OPTIONS.map((opt) => (
                      <option key={opt.id} value={opt.id}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
                {connected && (
                  <div>
                    <div className="mb-1.5 text-[11px] font-semibold text-slate-600">
                      DTMF Keypad
                    </div>
                    <div className="mx-auto grid max-w-[180px] grid-cols-3 gap-1.5">
                      {["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"].map((d) => (
                        <button
                          key={d}
                          type="button"
                          onClick={() => sendTelephonyDtmf(d)}
                          className="rounded-lg border border-slate-300 bg-white py-1.5 font-mono text-xs font-semibold text-slate-800 shadow-2xs hover:border-indigo-500 hover:bg-indigo-50 hover:text-indigo-700"
                        >
                          {d}
                        </button>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}

            {transport === "sip" && !hasActiveSession && (
              <div className="space-y-2 rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-xs">
                <input
                  value={sipDomain}
                  onChange={(e) => setSipDomain(e.target.value)}
                  placeholder="SIP Domain (e.g. sip.example.com:5060)"
                  className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
                <div className="grid grid-cols-2 gap-2">
                  <input
                    value={sipUser}
                    onChange={(e) => setSipUser(e.target.value)}
                    placeholder="SIP User"
                    className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                  <input
                    value={sipDialoutUri}
                    onChange={(e) => setSipDialoutUri(e.target.value)}
                    placeholder="Dialout URI (optional)"
                    className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                  />
                </div>
              </div>
            )}

            {transport === "moq" && !hasActiveSession && (
              <div className="rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-xs">
                <input
                  value={moqRelayUrl}
                  onChange={(e) => setMoqRelayUrl(e.target.value)}
                  placeholder="MOQ Relay URL (e.g. https://relay.example.com/moq)"
                  className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </div>
            )}

            {/* Audio Devices & Speaker Volume (shown only for browser-audio transports) */}
            {supportsBrowserAudio && (
              <div className="space-y-2.5 rounded-xl border border-slate-200 bg-slate-50/70 p-3 text-xs">
                {micDevices.length > 0 && (
                  <label className="block">
                    <span className="text-[11px] font-semibold text-slate-600">Microphone</span>
                    <select
                      value={selectedMicId}
                      onChange={(e) => void handleSwitchMicDevice(e.target.value)}
                      className="mt-1 w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
                    >
                      <option value="">System Default Microphone</option>
                      {micDevices.map((d) => (
                        <option key={d.deviceId} value={d.deviceId}>
                          {d.label}
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                {speakerDevices.length > 0 && (
                  <label className="block">
                    <span className="text-[11px] font-semibold text-slate-600">Speaker Output</span>
                    <select
                      value={selectedSpeakerId}
                      onChange={(e) => void handleSwitchSpeakerDevice(e.target.value)}
                      className="mt-1 w-full rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
                    >
                      <option value="">System Default Speaker</option>
                      {speakerDevices.map((d) => (
                        <option key={d.deviceId} value={d.deviceId}>
                          {d.label}
                        </option>
                      ))}
                    </select>
                  </label>
                )}

                <div className="flex items-center gap-2 pt-0.5">
                  <button
                    type="button"
                    onClick={() => setSpeakerMuted((m) => !m)}
                    className="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-600 hover:text-indigo-600"
                    title={speakerMuted ? "Unmute speaker" : "Mute speaker"}
                  >
                    {speakerMuted ? (
                      <VolumeX className="h-3.5 w-3.5 text-rose-500" />
                    ) : (
                      <Volume2 className="h-3.5 w-3.5" />
                    )}
                  </button>
                  <input
                    type="range"
                    min={0}
                    max={1}
                    step={0.05}
                    value={speakerMuted ? 0 : speakerVolume}
                    onChange={(e) => {
                      setSpeakerMuted(false);
                      setSpeakerVolume(Number(e.target.value));
                    }}
                    aria-label="Speaker volume"
                    className="h-1.5 flex-1 accent-indigo-600"
                  />
                  <span className="w-8 text-right font-mono text-[11px] text-slate-500 tabular-nums">
                    {speakerMuted ? "0%" : `${Math.round(speakerVolume * 100)}%`}
                  </span>
                </div>

                {!hasActiveSession && (
                  <label className="flex cursor-pointer items-center gap-2 pt-1 text-[11px] text-slate-600">
                    <input
                      type="checkbox"
                      checked={autoEnableMic}
                      onChange={(e) => setAutoEnableMic(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                    Auto-enable microphone on connect
                  </label>
                )}
              </div>
            )}

            <div className="flex gap-2.5 pt-1">
              {!hasActiveSession ? (
                <button
                  type="button"
                  onClick={handleConnect}
                  disabled={!selectedAgent || connecting || isAllOrgs}
                  className="flex flex-1 items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  <PhoneCall className="h-4 w-4" />
                  {connecting
                    ? "Claiming Pod..."
                    : supportsBrowserAudio
                      ? "Start & Connect"
                      : "Provision Session"}
                </button>
              ) : (
                <>
                  {connected && supportsBrowserAudio && (
                    <button
                      type="button"
                      onClick={handleToggleMic}
                      className={`flex flex-1 items-center justify-center gap-1.5 rounded-lg px-3 py-2.5 text-xs font-semibold text-white shadow-2xs transition ${
                        micEnabled
                          ? "bg-emerald-600 hover:bg-emerald-700"
                          : "bg-slate-700 hover:bg-slate-800"
                      }`}
                    >
                      {micEnabled ? <Mic className="h-4 w-4" /> : <MicOff className="h-4 w-4" />}
                      {micEnabled ? "Mic On" : "Enable Mic"}
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={handleDisconnect}
                    className="flex flex-1 items-center justify-center gap-1.5 rounded-lg bg-rose-600 px-3 py-2.5 text-xs font-semibold text-white shadow-2xs transition hover:bg-rose-700"
                  >
                    <PhoneOff className="h-4 w-4" /> Hang Up
                  </button>
                </>
              )}
            </div>

            {connected &&
              (transport === "livekit" ||
                transport === "websocket" ||
                transport === "smallwebrtc") && (
                <button
                  type="button"
                  onClick={handleTestAudioChime}
                  className="flex w-full items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:text-indigo-700"
                >
                  <Bell className="h-3.5 w-3.5" /> Play Agent Test Chime
                </button>
              )}

            {/* Session Metadata Strip */}
            <div className="divide-y divide-slate-100 border-t border-slate-200 pt-2 text-xs">
              <div className="flex items-center justify-between gap-2 py-2.5">
                <span className="text-slate-500">Session ID</span>
                {session ? (
                  <CopyChip value={session.sessionId} display={session.sessionId.slice(0, 12)} />
                ) : (
                  <span className="font-mono text-slate-400">—</span>
                )}
              </div>
              <div className="flex items-center justify-between gap-2 py-2.5">
                <span className="text-slate-500">Pod Name</span>
                {session ? (
                  <div className="flex items-center gap-1.5">
                    <CopyChip value={session.podName} maxWidthClass="max-w-[140px]" />
                    {onInspectPodLogs && (
                      <button
                        type="button"
                        onClick={() =>
                          onInspectPodLogs(
                            session.podName,
                            agents.find((a) => a.name === selectedAgent)?.namespace || activeNamespace
                          )
                        }
                        title="View live pod logs"
                        aria-label="View pod logs"
                        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-slate-200 bg-white text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                      >
                        <Terminal className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                ) : (
                  <span className="font-mono text-slate-400">—</span>
                )}
              </div>
              <div className="flex items-center justify-between gap-2 py-2.5">
                <span className="text-slate-500">Endpoint / Room</span>
                {session?.roomName ? (
                  <CopyChip value={session.roomName} />
                ) : session?.dailyRoom ? (
                  isSafeExternalUrl(session.dailyRoom) ? (
                    <a
                      href={session.dailyRoom}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="truncate font-mono text-indigo-600 hover:underline"
                    >
                      Open Daily Room
                    </a>
                  ) : (
                    <CopyChip value={session.dailyRoom} />
                  )
                ) : session?.sipUri ? (
                  <CopyChip value={session.sipUri} />
                ) : session?.moqNamespace ? (
                  <CopyChip value={session.moqNamespace} />
                ) : session?.offerUrl ? (
                  <div className="flex flex-wrap justify-end gap-1.5">
                    <CopyChip value={session.offerUrl} display="/api/offer" />
                    {session.whipUrl && <CopyChip value={session.whipUrl} display="WHIP" />}
                  </div>
                ) : (
                  <span className="font-mono text-slate-400">—</span>
                )}
              </div>
            </div>
          </div>

          {/* sr-only keeps <audio> elements active (unlike display:none) */}
          <div ref={audioContainerRef} className="sr-only" />
        </div>

        {/* Right 2/3: Live Audio & Latency + Session Event Console */}
        <div className="flex flex-col gap-5 lg:col-span-2">
          {/* Live Audio & Latency OR External Client Handoff Instructions */}
          <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs">
            {supportsBrowserAudio ? (
              <AudioWaveform
                connected={connected}
                micAnalyserRef={micAnalyserRef}
                micSourceRef={micSourceRef}
                agentAnalyserRef={agentAnalyserRef}
              />
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="text-base font-semibold text-slate-900">
                    External Client Handoff
                  </h2>
                </div>
                <div className="mt-3 space-y-2.5 rounded-xl border border-indigo-100 bg-indigo-50/40 p-4 text-xs text-slate-700">
                {transport === "daily" && (
                  <>
                    <div className="font-semibold text-slate-900">
                      Daily WebRTC Room Handoff
                    </div>
                    <p className="leading-relaxed text-slate-600">
                      Provisioning claims a warm agent pod and creates a Daily room. Join the
                      provisioned room in Daily Prebuilt or pass <code className="font-mono">dailyRoom</code>{" "}
                      + <code className="font-mono">dailyToken</code> to{" "}
                      <code className="font-mono">@pipecat-ai/daily-transport</code>.
                    </p>
                    {session?.dailyRoom && (
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        {isSafeExternalUrl(session.dailyRoom) && (
                          <a
                            href={session.dailyRoom}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
                          >
                            Open Daily Room ↗
                          </a>
                        )}
                        <CopyChip value={session.dailyRoom} display="Copy Room URL" />
                        {session.dailyToken && (
                          <CopyChip value={session.dailyToken} display="Copy Daily Token" />
                        )}
                      </div>
                    )}
                  </>
                )}
                {transport === "sip" && (
                  <>
                    <div className="font-semibold text-slate-900">
                      Direct SIP / RTP Session Handoff
                    </div>
                    <p className="leading-relaxed text-slate-600">
                      Browsers do not speak native SIP/RTP directly. Provisioning activates{" "}
                      <code className="font-mono">SIPTransport</code> (baresip) on the claimed pod —
                      connect from a SIP softphone (Linphone, Zoiper, baresip) or use{" "}
                      <strong>SIP &amp; Telephony → Place Outbound Call</strong> (or the{" "}
                      <strong>PSTN</strong> simulator tab for browser audio).
                    </p>
                    {session?.sipUri && (
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        <CopyChip value={session.sipUri} display={`SIP URI: ${session.sipUri}`} />
                        {session.sipDomain && (
                          <CopyChip
                            value={session.sipDomain}
                            display={`Domain: ${session.sipDomain}`}
                          />
                        )}
                      </div>
                    )}
                  </>
                )}
                {transport === "moq" && (
                  <>
                    <div className="font-semibold text-slate-900">
                      Media over QUIC (MOQ / WebTransport) Handoff
                    </div>
                    <p className="leading-relaxed text-slate-600">
                      Provisioning connects the claimed bot pod to your configured MOQ relay. Attach
                      a WebTransport / MOQ subscriber client using the namespace and track IDs
                      returned below.
                    </p>
                    {session && (
                      <div className="flex flex-wrap items-center gap-2 pt-1">
                        {session.moqRelayUrl && (
                          <CopyChip
                            value={session.moqRelayUrl}
                            display={`Relay: ${session.moqRelayUrl}`}
                          />
                        )}
                        {session.moqNamespace && (
                          <CopyChip
                            value={session.moqNamespace}
                            display={`Namespace: ${session.moqNamespace}`}
                          />
                        )}
                        {session.moqParticipantId && (
                          <CopyChip
                            value={session.moqParticipantId}
                            display={`Participant: ${session.moqParticipantId}`}
                          />
                        )}
                      </div>
                    )}
                  </>
                )}
                </div>
              </>
            )}

            <div className="mt-4 grid grid-cols-3 divide-x divide-slate-200 rounded-xl border border-slate-200 bg-slate-50/60">
              <div className="px-4 py-3">
                <div className="text-[11px] font-medium text-slate-500">Duration</div>
                <div className="mt-0.5 text-lg font-bold text-slate-900 tabular-nums">
                  {connected ? formatElapsed(elapsedSec) : "—"}
                </div>
              </div>
              <div className="px-4 py-3">
                <div className="text-[11px] font-medium text-slate-500">Audio Pipeline</div>
                <div className="mt-0.5 text-lg font-bold text-slate-900 tabular-nums">
                  {transport === "livekit"
                    ? "48kHz LiveKit"
                    : transport === "smallwebrtc"
                      ? "16kHz WebRTC"
                      : transport === "websocket"
                        ? "16kHz PCM"
                        : transport === "telephony"
                          ? `${telephonyCarrier.toUpperCase()} PSTN`
                          : transport === "daily"
                            ? "Daily RTC"
                            : transport === "sip"
                              ? "SIP / RTP"
                              : "QUIC / MOQ"}
                </div>
              </div>
              <div className="px-4 py-3">
                <div className="text-[11px] font-medium text-slate-500">Pod Claim</div>
                <div className="mt-0.5 text-lg font-bold text-slate-900 tabular-nums">
                  {claimMs != null ? `${claimMs}ms` : "—"}
                </div>
              </div>
            </div>
          </div>

          {/* Session Event Console */}
          <div className="flex flex-1 flex-col rounded-xl border border-slate-200 bg-white p-5 shadow-2xs">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-base font-semibold text-slate-900">Session Event Console</h2>
              {logs.length > 0 && (
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() =>
                      void copyLogs(logs.map((l) => `${l.time} ${l.message}`).join("\n"))
                    }
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-slate-200 bg-white px-2 text-xs font-medium text-slate-600 hover:bg-slate-50 hover:text-indigo-700"
                  >
                    {copiedLogs ? (
                      <Check className="h-3 w-3 text-emerald-600" />
                    ) : (
                      <Copy className="h-3 w-3" />
                    )}
                    {copiedLogs ? "Copied" : "Copy"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setLogs([])}
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-slate-200 bg-white px-2 text-xs font-medium text-slate-600 hover:bg-rose-50 hover:text-rose-600"
                  >
                    <Trash2 className="h-3 w-3" /> Clear
                  </button>
                </div>
              )}
            </div>
            <div
              ref={consoleRef}
              className="mt-3 min-h-[220px] flex-1 overflow-auto rounded-xl border border-slate-200 bg-slate-50 p-3 font-mono text-xs"
            >
              {logs.length === 0 ? (
                <div className="text-slate-500">
                  Ready to connect. Select an agent and click Start &amp; Connect — you will hear a
                  greeting chime and can speak into your microphone.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/70">
                  {logs.map((row) => {
                    const isErr = /error|failed|blocked|warning/i.test(row.message);
                    const isIn = row.message.startsWith("←");
                    const isOut = row.message.startsWith("→");
                    const msgCls = isErr
                      ? "text-rose-700 font-medium"
                      : isIn
                        ? "text-emerald-700"
                        : isOut
                          ? "text-indigo-700"
                          : "text-slate-800";
                    return (
                      <div key={row.id} className="flex gap-4 py-1.5">
                        <span className="shrink-0 text-slate-400 tabular-nums">{row.time}</span>
                        <span className={`break-words ${msgCls}`}>{row.message}</span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {transport === "websocket" && (
              <form onSubmit={sendWsMessage} className="mt-3 flex gap-2">
                <input
                  value={wsInput}
                  onChange={(e) => setWsInput(e.target.value)}
                  disabled={!connected}
                  placeholder="Enter WebSocket text message..."
                  className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none disabled:bg-slate-50"
                />
                <button
                  type="submit"
                  disabled={!connected || !wsInput.trim()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-40"
                >
                  <Send className="h-3.5 w-3.5" /> Send
                </button>
              </form>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
