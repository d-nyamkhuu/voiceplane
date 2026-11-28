import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bot,
  ChevronDown,
  ChevronRight,
  Clock,
  Download,
  Gauge,
  Hash,
  MessageSquare,
  PhoneForwarded,
  RefreshCw,
  Search,
  Send,
  Terminal,
  User,
  Volume2,
  Wrench,
  Zap
} from "lucide-react";
import {
  api,
  formatApiError,
  getSessionRecordingAudioUrl,
  type SessionEventRecord,
  type SessionRecord,
  type SessionRecordingInfoResponse,
  type SessionTimelineResponse
} from "../api/client";
import { StatusBadge } from "./Badges";
import { useToast } from "./Toast";
import { CopyChip, SlideOverDrawer } from "./ui";

interface Props {
  session: SessionRecord | null;
  canOperate?: boolean;
  onClose: () => void;
  onInspectPodLogs: (podName: string, podNamespace: string) => void;
  onRefresh?: () => void;
}

type ViewTab = "timeline" | "turns" | "tools";
type CategoryFilter =
  | "all"
  | "transcript"
  | "tool"
  | "interruption"
  | "dtmf"
  | "metric"
  | "error";

function formatOffset(ms: number): string {
  const clamped = Math.max(0, ms);
  const totalSec = clamped / 1000;
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec - mins * 60;
  return `${String(mins).padStart(2, "0")}:${secs.toFixed(1).padStart(4, "0")}`;
}

function formatBytes(bytes?: number | null): string {
  if (bytes == null || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

function formatJson(val: unknown): string {
  try {
    return JSON.stringify(val, null, 2);
  } catch {
    return String(val);
  }
}

interface SwimlaneSpan {
  id: string;
  startMs: number;
  endMs: number;
  label: string;
  tone: string;
  isPoint?: boolean;
}

export function SessionTimelineDrawer(props: Props) {
  if (!props.session) return null;
  return (
    <SessionTimelineDrawerBody
      key={props.session.sessionId}
      session={props.session}
      canOperate={props.canOperate}
      onClose={props.onClose}
      onInspectPodLogs={props.onInspectPodLogs}
      onRefresh={props.onRefresh}
    />
  );
}

function SessionTimelineDrawerBody({
  session,
  canOperate = true,
  onClose,
  onInspectPodLogs,
  onRefresh
}: Omit<Props, "session"> & { session: SessionRecord }) {
  const toast = useToast();
  const [data, setData] = useState<SessionTimelineResponse | null>(null);
  const [recording, setRecording] = useState<SessionRecordingInfoResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [viewTab, setViewTab] = useState<ViewTab>("timeline");
  const [categoryFilter, setCategoryFilter] = useState<CategoryFilter>("all");
  const [search, setSearch] = useState("");
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null);
  const [expandedTools, setExpandedTools] = useState<Record<string, boolean>>({});

  // Live call controls state
  const [activeControlPanel, setActiveControlPanel] = useState<"none" | "transfer" | "dtmf">(
    "none"
  );
  const [transferTo, setTransferTo] = useState("");
  const [transferMode, setTransferMode] = useState<"cold" | "warm">("cold");
  const [playDialtone, setPlayDialtone] = useState(false);
  const [transferBusy, setTransferBusy] = useState(false);
  const [dtmfDigits, setDtmfDigits] = useState("");
  const [dtmfBusy, setDtmfBusy] = useState(false);

  const sessionId = session.sessionId;
  const sessionStatus = session.status;
  const loadReqIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);

  const load = useCallback(
    async (silent = false) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const reqId = ++loadReqIdRef.current;
      if (!silent) setLoading(true);
      try {
        const [res, rec] = await Promise.all([
          api.getSessionTimeline(sessionId, controller.signal),
          api.getSessionRecording(sessionId, controller.signal).catch(() => null)
        ]);
        if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
        setData(res);
        setRecording(rec);
        setError(null);
      } catch (err) {
        if (
          reqId !== loadReqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setError(formatApiError(err));
      } finally {
        // Clear loading whenever the latest request finishes, even if a silent 3s poll superseded a manual refresh.
        if (reqId === loadReqIdRef.current) setLoading(false);
      }
    },
    [sessionId]
  );

  useEffect(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++loadReqIdRef.current;
    void Promise.all([
      api.getSessionTimeline(sessionId, controller.signal),
      api.getSessionRecording(sessionId, controller.signal).catch(() => null)
    ])
      .then(([res, rec]) => {
        if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
        setData(res);
        setRecording(rec);
        setError(null);
      })
      .catch((err) => {
        if (
          reqId !== loadReqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setError(formatApiError(err));
      })
      .finally(() => {
        if (reqId === loadReqIdRef.current) setLoading(false);
      });
    return () => {
      controller.abort();
      loadReqIdRef.current += 1;
    };
  }, [sessionId]);

  // Auto-poll live calls every 3s while drawer is open and tab is visible (non-overlapping)
  useEffect(() => {
    if ((data?.session.status ?? sessionStatus) !== "active") return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const schedule = () => {
      if (cancelled) return;
      timer = setTimeout(async () => {
        if (cancelled) return;
        if (document.visibilityState === "visible") {
          await load(true);
        }
        schedule();
      }, 3000);
    };
    schedule();
    return () => {
      cancelled = true;
      if (timer !== null) clearTimeout(timer);
    };
  }, [sessionId, data?.session.status, sessionStatus, load]);

  async function handleTransferSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!sessionId || !transferTo.trim()) return;
    setTransferBusy(true);
    try {
      const res = await api.transferSession(sessionId, {
        transferTo: transferTo.trim(),
        mode: transferMode,
        playDialtone
      });
      toast.success(
        `Initiated ${res.mode} call transfer`,
        `Transferred to ${res.transferTo} via ${res.provider}.`
      );
      setActiveControlPanel("none");
      setTransferTo("");
      onRefresh?.();
      await load(true);
    } catch (err) {
      toast.error("Call transfer failed", formatApiError(err));
    } finally {
      setTransferBusy(false);
    }
  }

  async function handleSendDtmf(digits: string) {
    const clean = digits.trim();
    if (!sessionId || !clean) return;
    setDtmfBusy(true);
    try {
      await api.sendSessionDtmf(sessionId, clean);
      toast.success(`Sent DTMF '${clean}'`);
      if (digits === dtmfDigits) setDtmfDigits("");
      await load(true);
    } catch (err) {
      toast.error("Failed to send DTMF", formatApiError(err));
    } finally {
      setDtmfBusy(false);
    }
  }

  const events = useMemo(() => data?.events ?? [], [data?.events]);
  const summary = data?.summary;
  const turns = data?.turns ?? [];

  const totalSpanMs = useMemo(() => {
    let maxEv = 0;
    for (const ev of events) {
      const end = ev.offsetMs + (ev.durationMs ?? 0);
      if (end > maxEv) maxEv = end;
    }
    if (maxEv > 0) return Math.max(1000, maxEv);
    return Math.max(1000, data?.session.durationMs ?? session?.durationMs ?? 1000);
  }, [data?.session.durationMs, session?.durationMs, events]);

  const swimlanes = useMemo(() => {
    const userSpans: SwimlaneSpan[] = [];
    const llmSpans: SwimlaneSpan[] = [];
    const toolSpans: SwimlaneSpan[] = [];
    const botAudioSpans: SwimlaneSpan[] = [];

    for (const ev of events) {
      if (ev.eventType === "user.speaking") {
        userSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + Math.max(250, ev.durationMs ?? 600),
          label: `User (${ev.durationMs ? `${(ev.durationMs / 1000).toFixed(1)}s` : "speech"})`,
          tone: "bg-sky-500"
        });
      } else if (ev.category === "interruption") {
        userSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + 200,
          label: "Barge-in interruption",
          tone: "bg-amber-500",
          isPoint: true
        });
      } else if (ev.category === "dtmf") {
        userSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + 200,
          label: ev.title || "DTMF tone",
          tone: "bg-cyan-600",
          isPoint: true
        });
      } else if (ev.eventType === "llm.response") {
        llmSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + Math.max(250, ev.durationMs ?? 500),
          label: ev.text ? `LLM: ${ev.text.slice(0, 48)}` : ev.title,
          tone: "bg-indigo-600"
        });
      } else if (ev.category === "tool" && ev.eventType !== "tool.started") {
        const tName = String(ev.payload?.toolName || ev.title);
        toolSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + Math.max(200, ev.durationMs ?? 300),
          label: `${tName}${ev.durationMs != null ? ` (${ev.durationMs}ms)` : ""}`,
          tone:
            ev.status === "error"
              ? "bg-rose-500"
              : ev.status === "cancelled"
                ? "bg-slate-400"
                : "bg-violet-600"
        });
      } else if (ev.eventType === "bot.speaking") {
        botAudioSpans.push({
          id: ev.id,
          startMs: ev.offsetMs,
          endMs: ev.offsetMs + Math.max(250, ev.durationMs ?? 800),
          label: `Bot Audio (${ev.durationMs ? `${(ev.durationMs / 1000).toFixed(1)}s` : "speech"})`,
          tone: "bg-emerald-500"
        });
      }
    }

    return [
      { key: "user", label: "User Speech", spans: userSpans },
      { key: "llm", label: "LLM", spans: llmSpans },
      { key: "tool", label: "Tool Calls", spans: toolSpans },
      { key: "bot", label: "Bot Audio", spans: botAudioSpans }
    ];
  }, [events]);

  const toolEvents = useMemo(
    () => events.filter((ev) => ev.category === "tool" && ev.eventType !== "tool.started"),
    [events]
  );

  const filteredEvents = useMemo(() => {
    const q = search.trim().toLowerCase();
    return events.filter((ev) => {
      if (categoryFilter === "transcript") {
        if (!["transcript", "llm", "speech"].includes(ev.category)) return false;
      } else if (categoryFilter !== "all" && ev.category !== categoryFilter) {
        return false;
      }
      if (!q) return true;
      return (
        ev.title.toLowerCase().includes(q) ||
        (ev.text || "").toLowerCase().includes(q) ||
        ev.eventType.toLowerCase().includes(q) ||
        JSON.stringify(ev.payload || {}).toLowerCase().includes(q)
      );
    });
  }, [events, categoryFilter, search]);

  function handleExportJson() {
    if (!data) return;
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `session-${data.session.sessionId.slice(0, 12)}-timeline.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  function selectAndScrollEvent(eventId: string) {
    setViewTab("timeline");
    setCategoryFilter("all");
    setSelectedEventId(eventId);
    setExpandedTools((prev) => ({ ...prev, [eventId]: true }));
    window.setTimeout(() => {
      document.getElementById(`timeline-ev-${eventId}`)?.scrollIntoView({
        behavior: "smooth",
        block: "center"
      });
    }, 60);
  }

  const activeSession = data?.session ?? session;
  const isLive = activeSession?.status === "active";
  const audioSrc = activeSession
    ? recording?.audioUrl || getSessionRecordingAudioUrl(activeSession.sessionId)
    : "";

  return (
    <SlideOverDrawer
      open={Boolean(session)}
      title={
        activeSession ? `Call Session Viewer · ${activeSession.agentName}` : "Call Session Viewer"
      }
      subtitle={
        activeSession
          ? `${activeSession.namespace} · ${activeSession.transport.toUpperCase()} · rev-${activeSession.revision.slice(0, 7)}`
          : undefined
      }
      widthClass="max-w-4xl"
      onClose={onClose}
    >
      <div className="space-y-5">
        {/* Session Header & Actions */}
        {activeSession && (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-slate-200 bg-slate-50/70 px-3.5 py-2.5">
            <div className="flex flex-wrap items-center gap-2">
              <CopyChip
                value={activeSession.sessionId}
                display={activeSession.sessionId.slice(0, 16)}
              />
              <StatusBadge status={activeSession.status} />
              {isLive && (
                <span className="inline-flex items-center gap-1.5 rounded-full bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700">
                  <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-indigo-600" />
                  Live · 3s poll
                </span>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {isLive && canOperate && (
                <>
                  <button
                    type="button"
                    onClick={() =>
                      setActiveControlPanel((p) => (p === "transfer" ? "none" : "transfer"))
                    }
                    className={`inline-flex min-h-[28px] items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-semibold transition ${
                      activeControlPanel === "transfer"
                        ? "border-indigo-600 bg-indigo-600 text-white"
                        : "border-indigo-200 bg-indigo-50 text-indigo-700 hover:bg-indigo-100"
                    }`}
                  >
                    <PhoneForwarded className="h-3.5 w-3.5" /> Transfer Call
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      setActiveControlPanel((p) => (p === "dtmf" ? "none" : "dtmf"))
                    }
                    className={`inline-flex min-h-[28px] items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-semibold transition ${
                      activeControlPanel === "dtmf"
                        ? "border-cyan-600 bg-cyan-600 text-white"
                        : "border-cyan-200 bg-cyan-50 text-cyan-800 hover:bg-cyan-100"
                    }`}
                  >
                    <Hash className="h-3.5 w-3.5" /> Send DTMF
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={() => onInspectPodLogs(activeSession.podName, activeSession.namespace)}
                className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
              >
                <Terminal className="h-3.5 w-3.5" /> Pod Logs
              </button>
              <button
                type="button"
                onClick={handleExportJson}
                disabled={!data}
                className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-40"
              >
                <Download className="h-3.5 w-3.5" /> Export JSON
              </button>
              <button
                type="button"
                onClick={() => void load()}
                disabled={loading}
                className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /> Refresh
              </button>
            </div>
          </div>
        )}

        {/* Live Call Controls Popover/Panel (Transfer + DTMF) */}
        {isLive && canOperate && activeControlPanel === "transfer" && (
          <form
            onSubmit={handleTransferSubmit}
            className="space-y-3 rounded-xl border border-indigo-200 bg-indigo-50/40 p-4 text-xs"
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-semibold text-slate-900">
                <PhoneForwarded className="h-4 w-4 text-indigo-600" />
                Transfer Live Call
              </div>
              <button
                type="button"
                onClick={() => setActiveControlPanel("none")}
                className="text-[11px] font-medium text-slate-500 hover:text-slate-800"
              >
                Close
              </button>
            </div>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <label className="block sm:col-span-2">
                <span className="font-semibold text-slate-700">
                  Destination Phone (E.164) or SIP URI
                </span>
                <input
                  value={transferTo}
                  onChange={(e) => setTransferTo(e.target.value)}
                  placeholder="+15551234567 or sip:human-support@pbx.example.com"
                  required
                  className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
              </label>
              <label className="block">
                <span className="font-semibold text-slate-700">Transfer Mode</span>
                <select
                  value={transferMode}
                  onChange={(e) => setTransferMode(e.target.value as "cold" | "warm")}
                  className="mt-1 w-full rounded-lg border border-slate-300 bg-white py-2 pl-2.5 text-xs text-slate-900"
                >
                  <option value="cold">Cold Transfer (REFER / Redirect)</option>
                  <option value="warm">Warm Transfer (Consult / Bridge)</option>
                </select>
              </label>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <label className="inline-flex cursor-pointer items-center gap-2 text-xs text-slate-700">
                <input
                  type="checkbox"
                  checked={playDialtone}
                  onChange={(e) => setPlayDialtone(e.target.checked)}
                  className="rounded border-slate-300 accent-indigo-600"
                />
                Play dialtone to caller during transfer handoff
              </label>
              <button
                type="submit"
                disabled={transferBusy || !transferTo.trim()}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-40"
              >
                <PhoneForwarded className="h-3.5 w-3.5" />
                {transferBusy ? "Transferring..." : "Execute Transfer"}
              </button>
            </div>
          </form>
        )}

        {isLive && canOperate && activeControlPanel === "dtmf" && (
          <div className="space-y-3 rounded-xl border border-cyan-200 bg-cyan-50/40 p-4 text-xs">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-semibold text-slate-900">
                <Hash className="h-4 w-4 text-cyan-700" />
                Send Live DTMF Tones
              </div>
              <button
                type="button"
                onClick={() => setActiveControlPanel("none")}
                className="text-[11px] font-medium text-slate-500 hover:text-slate-800"
              >
                Close
              </button>
            </div>
            <div className="flex flex-col gap-4 sm:flex-row sm:items-center">
              <div className="grid w-48 shrink-0 grid-cols-3 gap-1.5">
                {["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#"].map((d) => (
                  <button
                    key={d}
                    type="button"
                    disabled={dtmfBusy}
                    onClick={() => void handleSendDtmf(d)}
                    className="rounded-lg border border-slate-300 bg-white py-1.5 font-mono text-xs font-semibold text-slate-800 shadow-2xs hover:border-cyan-500 hover:bg-cyan-50 hover:text-cyan-800 disabled:opacity-40"
                  >
                    {d}
                  </button>
                ))}
              </div>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void handleSendDtmf(dtmfDigits);
                }}
                className="flex flex-1 gap-2"
              >
                <input
                  value={dtmfDigits}
                  onChange={(e) => setDtmfDigits(e.target.value)}
                  pattern="^[0-9A-D*#wW]+$"
                  placeholder="Sequence e.g. 1w234#"
                  className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
                <button
                  type="submit"
                  disabled={dtmfBusy || !dtmfDigits.trim()}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-cyan-700 px-3.5 py-2 text-xs font-semibold text-white hover:bg-cyan-800 disabled:opacity-40"
                >
                  <Send className="h-3.5 w-3.5" /> Send
                </button>
              </form>
            </div>
          </div>
        )}

        {/* Embedded Call Recording Audio Player */}
        {recording?.available && activeSession && (
          <div className="flex flex-col gap-3 rounded-xl border border-emerald-200 bg-emerald-50/40 p-4 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex items-center gap-2.5">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-emerald-100 text-emerald-700">
                <Volume2 className="h-4 w-4" />
              </div>
              <div>
                <div className="text-xs font-semibold text-slate-900">Call Audio Recording</div>
                <div className="text-[11px] text-slate-500">
                  {recording.contentType || "audio/wav"}
                  {recording.sizeBytes ? ` · ${formatBytes(recording.sizeBytes)}` : ""}
                  {recording.durationMs ? ` · ${(recording.durationMs / 1000).toFixed(1)}s` : ""}
                </div>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2.5">
              {canOperate ? (
                <>
                  <audio
                    controls
                    preload="metadata"
                    src={audioSrc}
                    className="h-9 w-full max-w-xs sm:w-64"
                  />
                  <a
                    href={audioSrc}
                    download={`session-${activeSession.sessionId.slice(0, 12)}.wav`}
                    className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg border border-emerald-300 bg-white px-3 text-xs font-semibold text-emerald-800 hover:bg-emerald-50"
                  >
                    <Download className="h-3.5 w-3.5" /> Download
                  </a>
                </>
              ) : (
                <span className="text-[11px] font-medium text-slate-500">
                  Audio playback and download require Operator role or higher.
                </span>
              )}
            </div>
          </div>
        )}

        {recording && !recording.available && (recording.egressIds?.length ?? 0) > 0 && (
          <div className="flex items-start gap-2.5 rounded-xl border border-slate-200 bg-slate-50 p-3.5 text-xs text-slate-600">
            <Volume2 className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" />
            <div>
              <div className="font-semibold text-slate-900">Recorded by LiveKit Egress</div>
              <div className="mt-0.5">
                The file is written to the Egress storage bucket and is not streamed through the
                dashboard. Egress ID{(recording.egressIds?.length ?? 0) > 1 ? "s" : ""}:{" "}
                <span className="font-mono text-slate-800">{recording.egressIds?.join(", ")}</span>
              </div>
            </div>
          </div>
        )}

        {error && (
          <div className="rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
            {error}
          </div>
        )}

        {/* KPI Summary Strip */}
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
          <div className="rounded-xl border border-slate-200 bg-white p-3">
            <div className="text-[11px] text-slate-500">Duration</div>
            <div className="mt-1 font-mono text-base font-bold text-slate-900 tabular-nums">
              {formatOffset(activeSession?.durationMs ?? totalSpanMs)}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-3">
            <div className="text-[11px] text-slate-500">Turns</div>
            <div className="mt-1 font-mono text-base font-bold text-slate-900 tabular-nums">
              {summary?.turnCount ?? 0}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-3">
            <div className="text-[11px] text-slate-500">Tool Calls</div>
            <div className="mt-1 flex items-baseline gap-1.5 font-mono text-base font-bold text-slate-900 tabular-nums">
              <span>{summary?.toolCallCount ?? 0}</span>
              {(summary?.toolErrorCount ?? 0) > 0 && (
                <span className="text-[11px] font-semibold text-rose-600">
                  ({summary?.toolErrorCount} err)
                </span>
              )}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-3">
            <div className="text-[11px] text-slate-500">Interruptions</div>
            <div className="mt-1 font-mono text-base font-bold text-amber-700 tabular-nums">
              {summary?.interruptionCount ?? 0}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-3">
            <div className="text-[11px] text-slate-500">Avg LLM / TTS</div>
            <div className="mt-1 font-mono text-sm font-bold text-indigo-700 tabular-nums">
              {summary?.avgLlmTtfbMs != null ? `${Math.round(summary.avgLlmTtfbMs)}ms` : "—"}
              <span className="mx-1 font-normal text-slate-300">/</span>
              {summary?.avgTtsTtfbMs != null ? `${Math.round(summary.avgTtsTtfbMs)}ms` : "—"}
            </div>
          </div>
        </div>

        {/* Interactive Swimlane Waterfall */}
        <section className="space-y-3 rounded-xl border border-slate-200 bg-white p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Activity className="h-4 w-4 text-indigo-600" />
              <h3 className="text-xs font-semibold text-slate-900">Call Execution Waterfall</h3>
            </div>
            <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-500">
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-xs bg-sky-500" /> User
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-xs bg-indigo-600" /> LLM
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-xs bg-violet-600" /> Tool
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-xs bg-emerald-500" /> Bot Audio
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-amber-500" /> Barge-in
              </span>
              <span className="inline-flex items-center gap-1">
                <span className="h-2 w-2 rounded-full bg-cyan-600" /> DTMF
              </span>
            </div>
          </div>

          {/* Time axis */}
          <div className="grid grid-cols-[92px_1fr] items-center gap-3 font-mono text-[10px] text-slate-400 tabular-nums">
            <span>Track</span>
            <div className="flex items-center justify-between border-b border-slate-100 pb-1">
              <span>00:00.0</span>
              <span>{formatOffset(totalSpanMs * 0.25)}</span>
              <span>{formatOffset(totalSpanMs * 0.5)}</span>
              <span>{formatOffset(totalSpanMs * 0.75)}</span>
              <span>{formatOffset(totalSpanMs)}</span>
            </div>
          </div>

          <div className="space-y-2">
            {swimlanes.map((lane) => (
              <div key={lane.key} className="grid grid-cols-[92px_1fr] items-center gap-3">
                <span className="truncate text-[11px] font-medium text-slate-600">{lane.label}</span>
                <div className="relative h-7 rounded-md bg-slate-100/90">
                  {lane.spans.map((sp) => {
                    const leftPct = Math.min(96, (sp.startMs / totalSpanMs) * 100);
                    const widthPct = sp.isPoint
                      ? 0
                      : Math.max(
                          2,
                          Math.min(100 - leftPct, ((sp.endMs - sp.startMs) / totalSpanMs) * 100)
                        );
                    return sp.isPoint ? (
                      <button
                        key={sp.id}
                        type="button"
                        onClick={() => selectAndScrollEvent(sp.id)}
                        title={`${formatOffset(sp.startMs)} · ${sp.label}`}
                        style={{ left: `${leftPct}%` }}
                        className="group absolute top-0 bottom-0 z-10 flex w-6 -translate-x-1/2 items-center justify-center"
                        aria-label={sp.label}
                      >
                        <span
                          className={`h-5 w-1.5 rounded-full ${sp.tone} ring-2 ring-white transition group-hover:scale-125`}
                        />
                      </button>
                    ) : (
                      <button
                        key={sp.id}
                        type="button"
                        onClick={() => selectAndScrollEvent(sp.id)}
                        title={`${formatOffset(sp.startMs)} → ${formatOffset(sp.endMs)} · ${sp.label}`}
                        style={{ left: `${leftPct}%`, width: `${widthPct}%` }}
                        className={`absolute top-0.5 bottom-0.5 min-h-[24px] min-w-[24px] overflow-hidden rounded px-1.5 text-left text-[10px] font-medium text-white shadow-2xs transition hover:brightness-110 ${sp.tone} ${
                          selectedEventId === sp.id ? "ring-2 ring-slate-900 ring-offset-1" : ""
                        }`}
                      >
                        <span className="block truncate">{widthPct > 8 ? sp.label : ""}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            ))}
          </div>
        </section>

        {/* Sub-view Tabs */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="inline-flex rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
            {[
              { id: "timeline" as const, label: `Timeline (${events.length})`, icon: Clock },
              { id: "turns" as const, label: `Turn Latency (${turns.length})`, icon: Gauge },
              { id: "tools" as const, label: `Tool Calls (${toolEvents.length})`, icon: Wrench }
            ].map((t) => {
              const Icon = t.icon;
              return (
                <button
                  key={t.id}
                  type="button"
                  onClick={() => setViewTab(t.id)}
                  className={`inline-flex min-h-[28px] items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition ${
                    viewTab === t.id
                      ? "bg-indigo-600 text-white"
                      : "text-slate-600 hover:bg-slate-100"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" /> {t.label}
                </button>
              );
            })}
          </div>

          {viewTab === "timeline" && (
            <div className="relative w-full max-w-xs">
              <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search transcript, tool name, DTMF..."
                className="w-full rounded-lg border border-slate-200 bg-white py-1.5 pr-3 pl-8 text-xs text-slate-900 placeholder:text-slate-400"
              />
            </div>
          )}
        </div>

        {/* Tab 1: Chronological Event & Transcript Feed */}
        {viewTab === "timeline" && (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center gap-1.5">
              {(
                [
                  { id: "all", label: "All Events" },
                  { id: "transcript", label: "Transcript & Speech" },
                  { id: "tool", label: "Tool Calls" },
                  { id: "interruption", label: "Interruptions" },
                  { id: "dtmf", label: "DTMF" },
                  { id: "metric", label: "Latency & Usage" },
                  { id: "error", label: "Errors" }
                ] as Array<{ id: CategoryFilter; label: string }>
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setCategoryFilter(f.id)}
                  className={`min-h-[26px] rounded-full px-2.5 py-0.5 text-[11px] font-medium transition ${
                    categoryFilter === f.id
                      ? "bg-slate-900 text-white"
                      : "border border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                  }`}
                >
                  {f.label}
                </button>
              ))}
            </div>

            {filteredEvents.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-200 bg-slate-50/70 p-6 text-center text-xs text-slate-500">
                {events.length <= 2
                  ? "No pipeline turn/tool events captured yet. SessionTimelineObserver is attached automatically on PipelineTask pipelines (or call runner_args.create_timeline_observer())."
                  : "No events match this filter."}
              </div>
            ) : (
              <div className="space-y-2">
                {filteredEvents.map((ev) => (
                  <TimelineEventCard
                    key={ev.id}
                    ev={ev}
                    selected={selectedEventId === ev.id}
                    expanded={Boolean(expandedTools[ev.id])}
                    onToggleExpand={() =>
                      setExpandedTools((prev) => ({ ...prev, [ev.id]: !prev[ev.id] }))
                    }
                  />
                ))}
              </div>
            )}
          </div>
        )}

        {/* Tab 2: Per-Turn Latency Breakdown */}
        {viewTab === "turns" && (
          <div className="space-y-3">
            {turns.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-200 bg-slate-50/70 p-6 text-center text-xs text-slate-500">
                No conversational turns recorded for this session.
              </div>
            ) : (
              turns.map((t) => {
                const totalLat = t.totalLatencyMs || 1;
                const sttPct = t.sttMs ? (t.sttMs / totalLat) * 100 : 0;
                const llmPct = t.llmTtfbMs ? (t.llmTtfbMs / totalLat) * 100 : 0;
                const toolPct = t.toolMs ? (t.toolMs / totalLat) * 100 : 0;
                const ttsPct = t.ttsTtfbMs ? (t.ttsTtfbMs / totalLat) * 100 : 0;
                return (
                  <div
                    key={t.turnIndex}
                    className="space-y-2.5 rounded-xl border border-slate-200 bg-white p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <span className="rounded-md bg-slate-900 px-2 py-0.5 font-mono text-[11px] font-semibold text-white">
                          Turn #{t.turnIndex}
                        </span>
                        <span className="font-mono text-[11px] text-slate-500 tabular-nums">
                          {formatOffset(t.startedAtMs)}
                          {t.endedAtMs != null ? ` → ${formatOffset(t.endedAtMs)}` : ""}
                        </span>
                        {t.toolCalls > 0 && (
                          <span className="inline-flex items-center gap-1 rounded bg-violet-50 px-1.5 py-0.5 text-[10px] font-semibold text-violet-700">
                            <Wrench className="h-2.5 w-2.5" /> {t.toolCalls} tool
                            {t.toolCalls > 1 ? "s" : ""}
                          </span>
                        )}
                        {t.interrupted && (
                          <span className="inline-flex items-center gap-1 rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800">
                            <Zap className="h-2.5 w-2.5" /> Interrupted
                          </span>
                        )}
                      </div>
                      <span className="font-mono text-xs font-semibold text-indigo-700 tabular-nums">
                        {t.totalLatencyMs != null ? `${Math.round(t.totalLatencyMs)}ms pipeline` : "—"}
                      </span>
                    </div>

                    {t.totalLatencyMs != null && (
                      <div className="space-y-1">
                        <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
                          {sttPct > 0 && <div className="bg-sky-500" style={{ width: `${sttPct}%` }} />}
                          {llmPct > 0 && (
                            <div className="bg-indigo-600" style={{ width: `${llmPct}%` }} />
                          )}
                          {toolPct > 0 && (
                            <div className="bg-violet-600" style={{ width: `${toolPct}%` }} />
                          )}
                          {ttsPct > 0 && (
                            <div className="bg-emerald-500" style={{ width: `${ttsPct}%` }} />
                          )}
                        </div>
                        <div className="flex flex-wrap items-center gap-3 font-mono text-[10px] text-slate-500 tabular-nums">
                          {t.sttMs != null && <span className="text-sky-700">STT {t.sttMs}ms</span>}
                          {t.llmTtfbMs != null && (
                            <span className="text-indigo-700">LLM TTFB {t.llmTtfbMs}ms</span>
                          )}
                          {t.toolMs != null && (
                            <span className="text-violet-700">Tools {t.toolMs}ms</span>
                          )}
                          {t.ttsTtfbMs != null && (
                            <span className="text-emerald-700">TTS TTFA {t.ttsTtfbMs}ms</span>
                          )}
                        </div>
                      </div>
                    )}

                    <div className="grid grid-cols-1 gap-2 text-xs sm:grid-cols-2">
                      {t.userText && (
                        <div className="rounded-lg bg-sky-50/70 px-3 py-2 text-slate-800">
                          <div className="mb-0.5 text-[10px] font-semibold text-sky-700 uppercase">
                            User
                          </div>
                          {t.userText}
                        </div>
                      )}
                      {t.botText && (
                        <div className="rounded-lg bg-indigo-50/60 px-3 py-2 text-slate-800">
                          <div className="mb-0.5 text-[10px] font-semibold text-indigo-700 uppercase">
                            Assistant
                          </div>
                          {t.botText}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })
            )}
          </div>
        )}

        {/* Tab 3: Tool Calls Only */}
        {viewTab === "tools" && (
          <div className="space-y-2.5">
            {toolEvents.length === 0 ? (
              <div className="rounded-xl border border-dashed border-slate-200 bg-slate-50/70 p-6 text-center text-xs text-slate-500">
                No tool / function calls were executed during this session.
              </div>
            ) : (
              toolEvents.map((ev) => (
                <TimelineEventCard
                  key={ev.id}
                  ev={ev}
                  selected={selectedEventId === ev.id}
                  expanded={expandedTools[ev.id] ?? true}
                  onToggleExpand={() =>
                    setExpandedTools((prev) => ({
                      ...prev,
                      [ev.id]: !(prev[ev.id] ?? true)
                    }))
                  }
                />
              ))
            )}
          </div>
        )}
      </div>
    </SlideOverDrawer>
  );
}

function TimelineEventCard({
  ev,
  selected,
  expanded,
  onToggleExpand
}: {
  ev: SessionEventRecord;
  selected: boolean;
  expanded: boolean;
  onToggleExpand: () => void;
}) {
  const isTool = ev.category === "tool";
  const isError = ev.category === "error" || ev.status === "error";
  const isInterruption = ev.category === "interruption";
  const isDtmf = ev.category === "dtmf";
  const isUserTranscript = ev.eventType === "user.transcript";
  const isBotResponse = ev.eventType === "llm.response";

  const dtmfDigits =
    isDtmf && (ev.payload?.digits || ev.payload?.digit)
      ? String(ev.payload.digits ?? ev.payload.digit)
      : null;

  const icon = isTool ? (
    <Wrench className={`h-3.5 w-3.5 ${isError ? "text-rose-600" : "text-violet-600"}`} />
  ) : isError ? (
    <AlertTriangle className="h-3.5 w-3.5 text-rose-600" />
  ) : isInterruption ? (
    <Zap className="h-3.5 w-3.5 text-amber-600" />
  ) : isDtmf ? (
    <Hash className="h-3.5 w-3.5 text-cyan-700" />
  ) : isUserTranscript ? (
    <User className="h-3.5 w-3.5 text-sky-600" />
  ) : isBotResponse ? (
    <Bot className="h-3.5 w-3.5 text-indigo-600" />
  ) : (
    <MessageSquare className="h-3.5 w-3.5 text-slate-400" />
  );

  const borderClass = selected
    ? "border-indigo-500 ring-1 ring-indigo-500/30 bg-indigo-50/20"
    : isError
      ? "border-rose-200 bg-rose-50/40"
      : isTool
        ? "border-violet-200/80 bg-violet-50/20"
        : isInterruption
          ? "border-amber-200 bg-amber-50/40"
          : isDtmf
            ? "border-cyan-200 bg-cyan-50/30"
            : "border-slate-200 bg-white";

  const hasToolDetails = Boolean(
    isTool &&
      (ev.payload?.arguments !== undefined ||
        ev.payload?.result !== undefined ||
        ev.payload?.error)
  );

  return (
    <div
      id={`timeline-ev-${ev.id}`}
      className={`rounded-xl border px-3.5 py-2.5 transition ${borderClass}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 items-start gap-2.5">
          <span className="mt-0.5 shrink-0 font-mono text-[11px] font-semibold text-slate-500 tabular-nums">
            +{formatOffset(ev.offsetMs)}
          </span>
          <span className="mt-0.5 shrink-0">{icon}</span>
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-xs font-semibold text-slate-900">{ev.title}</span>
              {isDtmf && (
                <span className="rounded bg-cyan-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-cyan-800">
                  DTMF{dtmfDigits ? `: ${dtmfDigits}` : ""}
                </span>
              )}
              {ev.turnIndex != null && ev.turnIndex > 0 && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                  T{ev.turnIndex}
                </span>
              )}
              {ev.durationMs != null && (
                <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600 tabular-nums">
                  {ev.durationMs}ms
                </span>
              )}
              {isTool && ev.status === "error" && (
                <span className="rounded bg-rose-100 px-1.5 py-0.5 text-[10px] font-semibold text-rose-700">
                  Failed
                </span>
              )}
              {isTool && ev.status === "ok" && (
                <span className="rounded bg-emerald-100 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-700">
                  OK
                </span>
              )}
            </div>
            {ev.text && (
              <p className="whitespace-pre-wrap text-xs leading-relaxed text-slate-700">
                {ev.text}
              </p>
            )}
          </div>
        </div>

        {hasToolDetails && (
          <button
            type="button"
            onClick={onToggleExpand}
            className="inline-flex min-h-[26px] shrink-0 items-center gap-1 rounded-md border border-violet-200 bg-white px-2 py-0.5 text-[11px] font-medium text-violet-700 hover:bg-violet-50"
          >
            {expanded ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
            {expanded ? "Hide Payload" : "Inspect I/O"}
          </button>
        )}
      </div>

      {hasToolDetails && expanded && (
        <div className="mt-2.5 grid grid-cols-1 gap-2.5 border-t border-violet-200/60 pt-2.5 sm:grid-cols-2">
          <div>
            <div className="mb-1 flex items-center justify-between text-[10px] font-semibold text-slate-500 uppercase">
              <span>Arguments</span>
              {Boolean(ev.payload?.toolCallId) && (
                <span className="font-mono font-normal normal-case text-slate-400">
                  {String(ev.payload.toolCallId)}
                </span>
              )}
            </div>
            <pre className="max-h-48 overflow-auto rounded-lg bg-slate-900 p-2.5 font-mono text-[11px] text-slate-100">
              {formatJson(ev.payload?.arguments ?? {})}
            </pre>
          </div>
          <div>
            <div className="mb-1 text-[10px] font-semibold text-slate-500 uppercase">
              {ev.payload?.error ? "Error" : "Result"}
            </div>
            <pre
              className={`max-h-48 overflow-auto rounded-lg p-2.5 font-mono text-[11px] ${
                ev.payload?.error
                  ? "bg-rose-950 text-rose-100"
                  : "bg-slate-900 text-emerald-200"
              }`}
            >
              {ev.payload?.error
                ? String(ev.payload.error)
                : formatJson(ev.payload?.result ?? null)}
            </pre>
          </div>
        </div>
      )}
    </div>
  );
}
