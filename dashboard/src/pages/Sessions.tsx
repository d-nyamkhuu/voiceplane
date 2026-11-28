import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { usePoll } from "../hooks/usePoll";
import { useSessionList } from "./useSessionList";
import {
  Activity,
  ChevronDown,
  ChevronRight,
  CircleDot,
  Disc,
  Play,
  Search,
  Square,
  Terminal
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type SessionAnalytics,
  type SessionRecord
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { SessionTimelineDrawer } from "../components/SessionTimelineDrawer";
import { useToast } from "../components/Toast";
import {
  ConfirmDialog,
  CopyChip,
  EmptyState,
  KpiSkeleton,
  TableSkeleton,
  formatRelativeTime,
  formatShortDateTime
} from "../components/ui";

interface Props {
  canOperate: boolean;
  /** The header's Live/Paused toggle. */
  liveSyncPaused: boolean;
  pollIntervalMs: number;
  /** Bumped by the header Refresh button. */
  refreshSeq: number;
  initialStatusFilter?: string | null;
  onConsumeStatusFilter?: () => void;
  onInspectPodLogs: (podName: string, podNamespace: string) => void;
  onUnauthorized?: () => void;
}

const SEARCH_DEBOUNCE_MS = 300;

function formatLiveDuration(startedAt: string, nowMs: number): string {
  const start = new Date(startedAt).getTime();
  if (Number.isNaN(start)) return "live";
  const sec = Math.max(0, Math.floor((nowMs - start) / 1000));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return m > 0 ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`;
}

export function Sessions({
  canOperate,
  liveSyncPaused,
  pollIntervalMs,
  refreshSeq,
  initialStatusFilter,
  onConsumeStatusFilter,
  onInspectPodLogs,
  onUnauthorized
}: Props) {
  const toast = useToast();
  const activeNs = getActiveNamespace();
  const [analytics, setAnalytics] = useState<SessionAnalytics | null>(null);
  const [analyticsRefreshSeq, setAnalyticsRefreshSeq] = useState(0);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [recordingOverrides, setRecordingOverrides] = useState<Record<string, string | null>>({});
  const [statusFilter, setStatusFilter] = useState<string>(initialStatusFilter || "all");
  const [prevInitialStatusFilter, setPrevInitialStatusFilter] = useState<string | null | undefined>(
    initialStatusFilter
  );
  if (initialStatusFilter !== prevInitialStatusFilter) {
    setPrevInitialStatusFilter(initialStatusFilter);
    if (initialStatusFilter) {
      setStatusFilter(initialStatusFilter);
    }
  }
  const [query, setQuery] = useState("");
  const [stopTarget, setStopTarget] = useState<SessionRecord | null>(null);
  const [timelineSession, setTimelineSession] = useState<SessionRecord | null>(null);
  const [stopping, setStopping] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const analyticsAbortRef = useRef<AbortController | null>(null);
  const analyticsReqIdRef = useRef(0);

  useEffect(() => {
    const id = setTimeout(() => setDebouncedQuery(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(id);
  }, [query]);

  // Status and search are applied by the gateway; the newest page is polled and
  // older rows load on demand (keyset `cursor` / `before` cursor).
  const {
    rows: sessions,
    visibleRows: filtered,
    loading: initialLoading,
    loadingMore,
    hasMore,
    error: listError,
    pagingFallback,
    reload,
    loadMore
  } = useSessionList({
    activeNs,
    status: statusFilter,
    search: debouncedQuery,
    paused: liveSyncPaused,
    pollIntervalMs,
    refreshSeq,
    onUnauthorized
  });
  const onRefresh = useCallback(() => {
    void reload();
    setAnalyticsRefreshSeq((n) => n + 1);
  }, [reload]);

  useEffect(() => {
    if (initialStatusFilter) {
      onConsumeStatusFilter?.();
    }
  }, [initialStatusFilter, onConsumeStatusFilter]);

  // Derive active recording state from session metadata (`egressIds` / `activeEgressId`)
  // merged with local start/stop overrides so UI updates immediately without syncing via effect.
  const recordings = useMemo(() => {
    const next: Record<string, string> = {};
    for (const s of sessions) {
      if (s.status !== "active") continue;
      if (Object.prototype.hasOwnProperty.call(recordingOverrides, s.sessionId)) {
        const override = recordingOverrides[s.sessionId];
        if (override) next[s.sessionId] = override;
        continue;
      }
      const meta = s.metadata || {};
      const egressIds = Array.isArray(meta.egressIds) ? (meta.egressIds as unknown[]) : [];
      const activeEgress =
        typeof meta.activeEgressId === "string" && meta.activeEgressId
          ? meta.activeEgressId
          : egressIds.length > 0
            ? String(egressIds[egressIds.length - 1] || "")
            : "";
      if (activeEgress) {
        next[s.sessionId] = activeEgress;
      }
    }
    return next;
  }, [sessions, recordingOverrides]);

  const hasActiveSessions = sessions.some((s) => s.status === "active");

  useEffect(() => {
    if (!hasActiveSessions) return;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [hasActiveSessions]);

  const pollAnalytics = useCallback(async () => {
    analyticsAbortRef.current?.abort();
    const controller = new AbortController();
    analyticsAbortRef.current = controller;
    const reqId = ++analyticsReqIdRef.current;
    try {
      const res = await api.getSessionAnalytics(controller.signal);
      if (reqId === analyticsReqIdRef.current && !controller.signal.aborted) {
        setAnalytics(res);
      }
    } catch (err) {
      if (
        reqId !== analyticsReqIdRef.current ||
        controller.signal.aborted ||
        (err instanceof DOMException && err.name === "AbortError")
      ) {
        return;
      }
      setAnalytics(null);
    }
  }, []);

  useEffect(() => {
    analyticsAbortRef.current?.abort();
    const controller = new AbortController();
    analyticsAbortRef.current = controller;
    const reqId = ++analyticsReqIdRef.current;
    void api
      .getSessionAnalytics(controller.signal)
      .then((res) => {
        if (reqId === analyticsReqIdRef.current && !controller.signal.aborted) {
          setAnalytics(res);
        }
      })
      .catch((err) => {
        if (
          reqId !== analyticsReqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setAnalytics(null);
      });
    return () => {
      controller.abort();
      analyticsReqIdRef.current += 1;
    };
  }, [activeNs, refreshSeq, analyticsRefreshSeq]);

  usePoll(pollAnalytics, {
    baseMs: Math.max(pollIntervalMs, 15_000),
    enabled: !liveSyncPaused
  });

  async function confirmStop() {
    if (!stopTarget) return;
    setStopping(true);
    try {
      await api.stopSession(stopTarget.sessionId);
      toast.success(
        "Session stopped",
        `Terminated ${stopTarget.sessionId.slice(0, 12)} on ${stopTarget.agentName}.`
      );
      setStopTarget(null);
      onRefresh();
    } catch (err) {
      toast.error("Failed to stop session", formatApiError(err));
    } finally {
      setStopping(false);
    }
  }

  async function handleToggleRecording(s: SessionRecord) {
    const activeEgress = recordings[s.sessionId];
    try {
      if (activeEgress) {
        await api.stopSessionRecording(s.sessionId, activeEgress);
        setRecordingOverrides((prev) => ({ ...prev, [s.sessionId]: null }));
        toast.info("Recording stopped", `Egress ${activeEgress} saved.`);
        onRefresh();
      } else {
        const res = await api.startSessionRecording(s.sessionId, true);
        const egressId = String(res.egress_id || res.egressId || "active");
        setRecordingOverrides((prev) => ({ ...prev, [s.sessionId]: egressId }));
        toast.success("Recording started", `Call recording (${egressId}) active.`);
        onRefresh();
      }
    } catch (err) {
      toast.error(
        "Recording failed",
        `${formatApiError(err)} (ensure autoRecord or livekitEgress.enabled=true)`
      );
    }
  }

  const finishedCount = (analytics?.completedSessions ?? 0) + (analytics?.errorSessions ?? 0);
  const successRate =
    finishedCount > 0
      ? `${(((analytics?.completedSessions ?? 0) / finishedCount) * 100).toFixed(1)}%`
      : "—";

  const hasPercentiles = Boolean(
    analytics &&
      (analytics.p50TtfbMs != null ||
        analytics.p95TtfbMs != null ||
        analytics.p50TtfaMs != null ||
        analytics.p95TtfaMs != null)
  );

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900">
          Sessions &amp; Voice Telemetry
        </h1>
        <p className="mt-0.5 text-xs text-slate-500">
          Metadata-only session ledger, p50/p95 latency rollups, live call controls, and opt-in
          call audio recording playback.
        </p>
      </div>

      {/* Unified Analytics Strip */}
      {initialLoading && !analytics ? (
        <KpiSkeleton count={4} />
      ) : (
        analytics && (
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
              <div className="text-xs font-medium text-slate-500">Success Rate</div>
              <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
                {successRate}
              </div>
              <div className="mt-1 text-[11px] text-slate-500 tabular-nums">
                {analytics.completedSessions.toLocaleString()} ok ·{" "}
                <span className={analytics.errorSessions > 0 ? "text-rose-600" : ""}>
                  {analytics.errorSessions.toLocaleString()} errors
                </span>
              </div>
            </div>
            <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
              <div className="text-xs font-medium text-slate-500">Avg TTFB / TTFA</div>
              <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
                {analytics.avgTtfbMs != null ? `${Math.round(analytics.avgTtfbMs)}ms` : "—"}
                <span className="mx-1 font-normal text-slate-300">/</span>
                {analytics.avgTtfaMs != null ? `${Math.round(analytics.avgTtfaMs)}ms` : "—"}
              </div>
              {hasPercentiles ? (
                <div className="mt-1 font-mono text-[11px] text-slate-500 tabular-nums">
                  p50/p95 TTFB{" "}
                  {analytics.p50TtfbMs != null ? `${Math.round(analytics.p50TtfbMs)}` : "—"}/
                  {analytics.p95TtfbMs != null ? `${Math.round(analytics.p95TtfbMs)}ms` : "—"}
                  {(analytics.p50TtfaMs != null || analytics.p95TtfaMs != null) && (
                    <>
                      {" · "}TTFA{" "}
                      {analytics.p50TtfaMs != null ? `${Math.round(analytics.p50TtfaMs)}` : "—"}/
                      {analytics.p95TtfaMs != null ? `${Math.round(analytics.p95TtfaMs)}ms` : "—"}
                    </>
                  )}
                </div>
              ) : (
                <div className="mt-1 text-[11px] text-slate-500 tabular-nums">
                  Avg duration {(analytics.avgDurationMs / 1000).toFixed(1)}s
                </div>
              )}
            </div>
            <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
              <div className="text-xs font-medium text-slate-500">LLM Tokens</div>
              <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
                {analytics.totalLlmTokens.toLocaleString()}
              </div>
              <div className="mt-1 text-[11px] text-slate-500 tabular-nums">
                Across {analytics.totalSessions.toLocaleString()} sessions · avg{" "}
                {(analytics.avgDurationMs / 1000).toFixed(1)}s
              </div>
            </div>
            <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
              <div className="text-xs font-medium text-slate-500">TTS Characters</div>
              <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
                {analytics.totalTtsChars.toLocaleString()}
              </div>
              <div className="mt-1 text-[11px] text-slate-500 tabular-nums">
                {analytics.activeSessions} currently live
              </div>
            </div>
          </div>
        )
      )}

      {/* Filters */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative w-full max-w-sm">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search session ID, agent, or pod..."
            className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
          />
        </div>
        <div className="inline-flex flex-wrap rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
          {["all", "active", "completed", "cancelled", "timeout", "error"].map((st) => (
            <button
              key={st}
              type="button"
              onClick={() => setStatusFilter(st)}
              className={`whitespace-nowrap rounded-md px-2.5 py-1 font-medium capitalize transition ${
                statusFilter === st
                  ? "bg-indigo-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {st}
            </button>
          ))}
        </div>
      </div>

      {listError && (
        <div className="flex items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs text-amber-900">
          <span>Could not load sessions: {listError}</span>
          <button
            type="button"
            onClick={onRefresh}
            className="shrink-0 font-semibold text-amber-800 underline hover:text-amber-950"
          >
            Retry
          </button>
        </div>
      )}

      {/* Sessions Table */}
      {initialLoading ? (
        <TableSkeleton rows={5} cols={8} />
      ) : filtered.length === 0 ? (
        <EmptyState
          icon={Play}
          title="No sessions match this filter"
          description={
            <>
              Start a test call in Voice Playground or invoke{" "}
              <code className="rounded bg-slate-100 px-1.5 py-0.5">
                POST /v1/public/&#123;agent&#125;/start
              </code>
              .
            </>
          }
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="whitespace-nowrap px-2.5 py-3">Session ID</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Agent</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Transport</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Status</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Pod</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Duration</th>
                  <th className="whitespace-nowrap px-2.5 py-3">Started</th>
                  <th className="whitespace-nowrap px-2.5 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {filtered.map((s) => {
                  const isOpen = expanded === s.sessionId;
                  const isRec = Boolean(recordings[s.sessionId]);
                  const meta = s.metadata || {};
                  const rm = (meta.runnerMetrics as Record<string, unknown> | undefined) ?? meta;
                  const egressIds = Array.isArray(meta.egressIds)
                    ? (meta.egressIds as unknown[])
                    : [];
                  // Playable = audio the gateway stores and streams to the viewer. Sessions recorded
                  // only by LiveKit Egress have their file in the Egress bucket, not here.
                  const playable = Boolean(
                    meta.hasRecording || meta.recordingPath || meta.recordingAvailable || isRec
                  );
                  const egressOnly = !playable && egressIds.length > 0;
                  const hasRecording = playable || egressOnly;
                  return (
                    <React.Fragment key={s.sessionId}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="whitespace-nowrap px-2.5 py-3 font-mono text-slate-800">
                          <div className="inline-flex items-center gap-1.5">
                            <button
                              type="button"
                              onClick={() => setExpanded(isOpen ? null : s.sessionId)}
                              aria-expanded={isOpen}
                              className="inline-flex min-h-[26px] items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-slate-800 hover:bg-indigo-50 hover:text-indigo-700"
                              title="Inspect session telemetry"
                            >
                              {isOpen ? (
                                <ChevronDown className="h-3.5 w-3.5" />
                              ) : (
                                <ChevronRight className="h-3.5 w-3.5" />
                              )}
                              {s.sessionId.slice(0, 12)}
                            </button>
                            {hasRecording && (
                              <button
                                type="button"
                                onClick={() => setTimelineSession(s)}
                                title={
                                  egressOnly
                                    ? "Recorded by LiveKit Egress to its storage bucket — open viewer for the egress ID"
                                    : "Call audio recording available — open viewer to listen"
                                }
                                className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 font-sans text-[10px] font-semibold ${
                                  egressOnly
                                    ? "border-slate-200 bg-slate-50 text-slate-600 hover:bg-slate-100"
                                    : "border-emerald-200 bg-emerald-50 text-emerald-700 hover:bg-emerald-100"
                                }`}
                              >
                                <Disc className="h-2.5 w-2.5" /> {egressOnly ? "Egress" : "Recorded"}
                              </button>
                            )}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3">
                          <div className="max-w-[165px] truncate font-semibold text-slate-900">
                            {s.agentName}
                          </div>
                          <div className="font-mono text-[11px] text-slate-500">{s.namespace}</div>
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3">
                          <span className="whitespace-nowrap rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                            {s.transport}
                          </span>
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3">
                          <StatusBadge status={s.status} />
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3 font-mono text-slate-600">
                          <span title={s.podName} className="inline-block max-w-[105px] truncate">
                            {s.podName}
                          </span>
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3 font-mono text-slate-700 tabular-nums">
                          {s.durationMs != null ? (
                            `${(s.durationMs / 1000).toFixed(1)}s`
                          ) : (
                            <span className="inline-flex items-center gap-1.5 text-indigo-700">
                              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-indigo-500" />
                              {formatLiveDuration(s.startedAt, nowMs)}
                            </span>
                          )}
                        </td>
                        <td
                          title={formatShortDateTime(s.startedAt)}
                          className="whitespace-nowrap px-2.5 py-3 text-slate-500 tabular-nums"
                        >
                          {formatRelativeTime(s.startedAt)}
                        </td>
                        <td className="whitespace-nowrap px-2.5 py-3 text-right">
                          <div className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => setTimelineSession(s)}
                              aria-label={`Open call timeline for ${s.sessionId.slice(0, 12)}`}
                              className="inline-flex h-7 items-center gap-1 rounded-lg border border-indigo-200 bg-indigo-50/70 px-2 text-xs font-medium text-indigo-700 hover:bg-indigo-100"
                              title="Open Call Session Viewer (timeline, recording, live controls)"
                            >
                              <Activity className="h-3.5 w-3.5" /> Trace
                            </button>
                            <button
                              type="button"
                              onClick={() => onInspectPodLogs(s.podName, s.namespace)}
                              aria-label={`View pod logs for ${s.podName}`}
                              className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                              title="View pod logs"
                            >
                              <Terminal className="h-3.5 w-3.5" />
                            </button>
                            {canOperate && s.status === "active" && s.transport === "livekit" && (
                              <button
                                type="button"
                                onClick={() => void handleToggleRecording(s)}
                                className={`inline-flex h-7 items-center gap-1 rounded-lg border px-2 text-xs font-medium ${
                                  isRec
                                    ? "border-amber-200 bg-amber-50 text-amber-800 hover:bg-amber-100"
                                    : "border-slate-200 bg-white text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                                }`}
                                title="Start/Stop opt-in LiveKit Egress recording"
                              >
                                <CircleDot className="h-3 w-3" />
                                {isRec ? "Stop Rec" : "Rec"}
                              </button>
                            )}
                            {canOperate && s.status === "active" && (
                              <button
                                type="button"
                                onClick={() => setStopTarget(s)}
                                className="inline-flex h-7 items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-2 text-xs font-medium text-rose-700 hover:bg-rose-100"
                              >
                                <Square className="h-3 w-3" /> Stop
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                      {isOpen && (
                        <tr className="bg-slate-50/80">
                          <td colSpan={8} className="px-6 py-4">
                            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                              <CopyChip value={s.sessionId} display={`Session: ${s.sessionId}`} />
                              <span className="text-[11px] text-slate-500">
                                Started {new Date(s.startedAt).toLocaleString()}
                              </span>
                            </div>
                            <div className="grid grid-cols-2 gap-3 rounded-xl border border-slate-200 bg-white p-4 text-xs sm:grid-cols-4">
                              <div>
                                <div className="text-[11px] text-slate-400">Namespace</div>
                                <div className="mt-0.5 font-mono font-medium text-slate-800">
                                  {s.namespace}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">Revision</div>
                                <div className="mt-0.5 font-mono text-slate-700">{s.revision}</div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">Claim Type</div>
                                <div className="mt-0.5 font-mono font-medium text-emerald-700">
                                  {String(meta.claimType || "—")}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">LiveKit Room</div>
                                <div className="mt-0.5 truncate font-mono text-slate-700">
                                  {String(meta.roomName || "—")}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">TTFB / TTFA</div>
                                <div className="mt-0.5 font-mono font-medium text-indigo-700">
                                  {rm.ttfbMs != null ? `${rm.ttfbMs}ms` : "—"} /{" "}
                                  {rm.ttfaMs != null ? `${rm.ttfaMs}ms` : "—"}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">LLM Tokens</div>
                                <div className="mt-0.5 font-mono text-slate-800">
                                  {rm.llmTokens != null ? String(rm.llmTokens) : "—"}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">TTS Chars</div>
                                <div className="mt-0.5 font-mono text-slate-800">
                                  {rm.ttsChars != null ? String(rm.ttsChars) : "—"}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">Exit Reason</div>
                                <div className="mt-0.5 font-mono text-amber-700">
                                  {s.exitReason || "—"}
                                </div>
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {!initialLoading && (hasMore || sessions.length > 0) && (
        <div className="flex flex-wrap items-center justify-between gap-3 text-xs text-slate-500">
          <span className="tabular-nums">
            Showing {filtered.length.toLocaleString()} session{filtered.length === 1 ? "" : "s"}
            {pagingFallback ? " (this gateway does not support paging cursors)" : ""}
          </span>
          {hasMore && (
            <button
              type="button"
              onClick={() => void loadMore()}
              disabled={loadingMore}
              className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 font-medium text-slate-700 shadow-2xs hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-50"
            >
              {loadingMore ? "Loading…" : "Load older sessions"}
            </button>
          )}
        </div>
      )}

      <ConfirmDialog
        open={Boolean(stopTarget)}
        title={`Stop live session '${stopTarget?.sessionId.slice(0, 12)}'?`}
        description={`This immediately disconnects the active call on '${stopTarget?.agentName}' (${stopTarget?.podName}) and releases the pod.`}
        confirmLabel="Stop Session"
        busy={stopping}
        onConfirm={() => void confirmStop()}
        onCancel={() => setStopTarget(null)}
      />

      <SessionTimelineDrawer
        session={
          timelineSession
            ? sessions.find((s) => s.sessionId === timelineSession.sessionId) || timelineSession
            : null
        }
        canOperate={canOperate}
        onClose={() => setTimelineSession(null)}
        onInspectPodLogs={onInspectPodLogs}
        onRefresh={onRefresh}
      />
    </div>
  );
}
