import React, { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, CircleDot, Search, Square } from "lucide-react";
import { api, getActiveNamespace, type SessionAnalytics, type SessionRecord } from "../api/client";
import { StatusBadge } from "../components/Badges";

interface Props {
  sessions: SessionRecord[];
  canOperate: boolean;
  onRefresh: () => void;
}

export function Sessions({ sessions, canOperate, onRefresh }: Props) {
  const activeNs = getActiveNamespace();
  const [analytics, setAnalytics] = useState<SessionAnalytics | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [recordings, setRecordings] = useState<Record<string, string>>({});
  const [statusFilter, setStatusFilter] = useState<string>("all");
  const [query, setQuery] = useState("");
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    api
      .getSessionAnalytics()
      .then(setAnalytics)
      .catch(() => setAnalytics(null));
  }, [activeNs, sessions.length]);

  async function handleStop(sessionId: string) {
    await api.stopSession(sessionId);
    onRefresh();
  }

  async function handleToggleRecording(s: SessionRecord) {
    setNotice(null);
    const activeEgress = recordings[s.sessionId];
    try {
      if (activeEgress) {
        await api.stopSessionRecording(s.sessionId, activeEgress);
        setRecordings((prev) => {
          const copy = { ...prev };
          delete copy[s.sessionId];
          return copy;
        });
        setNotice(
          `Stopped LiveKit Egress recording (${activeEgress}) for ${s.sessionId.slice(0, 12)}.`
        );
      } else {
        const res = await api.startSessionRecording(s.sessionId, true);
        const egressId = String(res.egress_id || "active");
        setRecordings((prev) => ({ ...prev, [s.sessionId]: egressId }));
        setNotice(
          `Started LiveKit Egress recording (${egressId}) for ${s.sessionId.slice(0, 12)}.`
        );
      }
    } catch (err) {
      setNotice(`Recording request failed (is livekitEgress.enabled=true?): ${err}`);
    }
  }

  const filtered = sessions.filter((s) => {
    if (statusFilter !== "all" && s.status !== statusFilter) return false;
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      s.sessionId.toLowerCase().includes(q) ||
      s.agentName.toLowerCase().includes(q) ||
      s.podName.toLowerCase().includes(q) ||
      s.namespace.toLowerCase().includes(q)
    );
  });

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900">
          Sessions &amp; Voice Telemetry
        </h1>
        <p className="mt-0.5 text-xs text-slate-500">
          Metadata-only session ledger and latency rollups (no conversational audio or PII stored
          unless opt-in LiveKit Egress recording is triggered).
        </p>
      </div>

      {/* Analytics Strip (moved from old Governance page) */}
      {analytics && (
        <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs font-medium text-slate-500">Avg Duration</div>
            <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
              {(analytics.avgDurationMs / 1000).toFixed(1)}s
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs font-medium text-slate-500">Avg TTFB / TTFA</div>
            <div className="mt-1.5 text-2xl font-bold text-emerald-700 tabular-nums">
              {analytics.avgTtfbMs != null ? `${analytics.avgTtfbMs}ms` : "—"}
              <span className="mx-1 text-slate-300">/</span>
              {analytics.avgTtfaMs != null ? `${analytics.avgTtfaMs}ms` : "—"}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs font-medium text-slate-500">LLM Tokens</div>
            <div className="mt-1.5 text-2xl font-bold text-slate-900 tabular-nums">
              {analytics.totalLlmTokens.toLocaleString()}
            </div>
          </div>
          <div className="rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
            <div className="text-xs font-medium text-slate-500">TTS Characters</div>
            <div className="mt-1.5 text-2xl font-bold text-indigo-700 tabular-nums">
              {analytics.totalTtsChars.toLocaleString()}
            </div>
          </div>
        </div>
      )}

      {notice && (
        <div className="rounded-xl border border-indigo-200 bg-indigo-50 px-4 py-3 text-xs text-indigo-800">
          {notice}
        </div>
      )}

      {/* Filters */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative w-full max-w-sm">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search session ID, agent, pod, or namespace..."
            className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
          />
        </div>
        <div className="inline-flex rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
          {["all", "active", "completed", "cancelled", "error"].map((st) => (
            <button
              key={st}
              type="button"
              onClick={() => setStatusFilter(st)}
              className={`rounded-md px-2.5 py-1 font-medium capitalize transition ${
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

      {/* Sessions Table */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
              <tr>
                <th className="px-4 py-3">Session ID</th>
                <th className="px-4 py-3">Agent</th>
                <th className="px-4 py-3">Transport</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Pod</th>
                <th className="px-4 py-3">Duration</th>
                <th className="px-4 py-3">Started</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/80">
              {filtered.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-6 py-12 text-center text-slate-500">
                    No sessions match this filter. Start one in Voice Playground or via{" "}
                    <code className="rounded bg-slate-100 px-1.5 py-0.5">
                      POST /v1/public/&#123;agent&#125;/start
                    </code>
                    .
                  </td>
                </tr>
              ) : (
                filtered.map((s) => {
                  const isOpen = expanded === s.sessionId;
                  const isRec = Boolean(recordings[s.sessionId]);
                  const meta = s.metadata || {};
                  return (
                    <React.Fragment key={s.sessionId}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="px-4 py-3 font-mono text-slate-800">
                          <button
                            onClick={() => setExpanded(isOpen ? null : s.sessionId)}
                            className="inline-flex items-center gap-1.5 rounded-md bg-slate-100 px-2 py-0.5 text-slate-800 hover:bg-indigo-50 hover:text-indigo-700"
                            title="Inspect session telemetry"
                          >
                            {isOpen ? (
                              <ChevronDown className="h-3.5 w-3.5" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5" />
                            )}
                            {s.sessionId.slice(0, 12)}
                          </button>
                        </td>
                        <td className="px-4 py-3">
                          <div className="font-semibold text-slate-900">{s.agentName}</div>
                          <div className="font-mono text-[10px] text-slate-500">{s.namespace}</div>
                        </td>
                        <td className="px-4 py-3">
                          <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                            {s.transport}
                          </span>
                        </td>
                        <td className="px-4 py-3">
                          <StatusBadge status={s.status} />
                        </td>
                        <td className="px-4 py-3 font-mono text-slate-600">{s.podName}</td>
                        <td className="px-4 py-3 font-mono text-slate-700 tabular-nums">
                          {s.durationMs != null ? `${(s.durationMs / 1000).toFixed(1)}s` : "live"}
                        </td>
                        <td className="px-4 py-3 text-slate-500 tabular-nums">
                          {new Date(s.startedAt).toLocaleTimeString()}
                        </td>
                        <td className="px-4 py-3 text-right">
                          {canOperate ? (
                            <div className="inline-flex items-center gap-1.5">
                              {s.status === "active" && s.transport === "livekit" && (
                                <button
                                  onClick={() => handleToggleRecording(s)}
                                  className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium ${
                                    isRec
                                      ? "border-amber-200 bg-amber-50 text-amber-800 hover:bg-amber-100"
                                      : "border-slate-200 bg-white text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                                  }`}
                                  title="Start/Stop opt-in LiveKit Egress recording"
                                >
                                  <CircleDot className="h-3 w-3" />
                                  {isRec ? "Stop Rec" : "Record"}
                                </button>
                              )}
                              {s.status === "active" && (
                                <button
                                  onClick={() => handleStop(s.sessionId)}
                                  className="inline-flex items-center gap-1 rounded-lg border border-rose-200 bg-rose-50 px-2.5 py-1 text-xs font-medium text-rose-700 hover:bg-rose-100"
                                >
                                  <Square className="h-3 w-3" /> Stop
                                </button>
                              )}
                            </div>
                          ) : (
                            <span className="text-[11px] text-slate-400">Read-only</span>
                          )}
                        </td>
                      </tr>
                      {isOpen && (
                        <tr className="bg-slate-50/80">
                          <td colSpan={8} className="px-6 py-4">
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
                                  {meta.ttfbMs != null ? `${meta.ttfbMs}ms` : "—"} /{" "}
                                  {meta.ttfaMs != null ? `${meta.ttfaMs}ms` : "—"}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">LLM Tokens</div>
                                <div className="mt-0.5 font-mono text-slate-800">
                                  {meta.llmTokens != null ? String(meta.llmTokens) : "—"}
                                </div>
                              </div>
                              <div>
                                <div className="text-[11px] text-slate-400">TTS Chars</div>
                                <div className="mt-0.5 font-mono text-slate-800">
                                  {meta.ttsChars != null ? String(meta.ttsChars) : "—"}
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
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
