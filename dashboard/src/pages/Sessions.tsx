import React, { useState } from "react";
import { ChevronDown, ChevronRight, CircleDot, Square } from "lucide-react";
import { api, type SessionRecord } from "../api/client";
import { StatusBadge } from "../components/Badges";

interface Props {
  sessions: SessionRecord[];
  onRefresh: () => void;
}

export function Sessions({ sessions, onRefresh }: Props) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const [recordings, setRecordings] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState<string | null>(null);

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
        setNotice(`Stopped LiveKit Egress recording (${activeEgress}) for ${s.sessionId.slice(0, 12)}.`);
      } else {
        const res = await api.startSessionRecording(s.sessionId, true);
        const egressId = String(res.egress_id || "active");
        setRecordings((prev) => ({ ...prev, [s.sessionId]: egressId }));
        setNotice(`Started LiveKit Egress recording (${egressId}) for ${s.sessionId.slice(0, 12)}.`);
      }
    } catch (err) {
      setNotice(`Recording request failed (is livekitEgress.enabled=true?): ${err}`);
    }
  }

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-lg font-semibold text-white">Session Ledger</h1>
        <p className="text-xs text-slate-400">
          Metadata-only session telemetry (no conversational audio or PII stored unless opt-in
          LiveKit Egress recording is triggered).
        </p>
      </div>

      {notice && (
        <div className="rounded-lg border border-sky-500/40 bg-sky-500/10 p-3 text-xs text-sky-200">
          {notice}
        </div>
      )}

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 bg-slate-950/60 text-slate-400">
            <tr>
              <th className="px-4 py-3 font-medium">Session ID</th>
              <th className="px-4 py-3 font-medium">Agent</th>
              <th className="px-4 py-3 font-medium">Transport</th>
              <th className="px-4 py-3 font-medium">Status</th>
              <th className="px-4 py-3 font-medium">Pod</th>
              <th className="px-4 py-3 font-medium">Duration</th>
              <th className="px-4 py-3 font-medium">Started</th>
              <th className="px-4 py-3 text-right font-medium">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {sessions.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                  No sessions recorded in this namespace yet. Start one from the Playground or via{" "}
                  <code>POST /v1/public/&#123;agent&#125;/start</code>.
                </td>
              </tr>
            ) : (
              sessions.map((s) => {
                const isOpen = expanded === s.sessionId;
                const isRec = Boolean(recordings[s.sessionId]);
                const meta = s.metadata || {};
                return (
                  <React.Fragment key={s.sessionId}>
                    <tr className="hover:bg-slate-800/30">
                      <td className="px-4 py-3 font-mono text-slate-200">
                        <button
                          onClick={() => setExpanded(isOpen ? null : s.sessionId)}
                          className="inline-flex items-center gap-1 hover:text-sky-300"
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
                      <td className="px-4 py-3 font-medium text-white">
                        <div>{s.agentName}</div>
                        <div className="font-mono text-[10px] text-indigo-300">{s.namespace}</div>
                      </td>
                      <td className="px-4 py-3 uppercase text-indigo-300">{s.transport}</td>
                      <td className="px-4 py-3">
                        <StatusBadge status={s.status} />
                      </td>
                      <td className="px-4 py-3 font-mono text-slate-400">{s.podName}</td>
                      <td className="px-4 py-3 font-mono text-slate-300">
                        {s.durationMs != null ? `${(s.durationMs / 1000).toFixed(1)}s` : "live"}
                      </td>
                      <td className="px-4 py-3 text-slate-400">
                        {new Date(s.startedAt).toLocaleTimeString()}
                      </td>
                      <td className="px-4 py-3 text-right">
                        <div className="inline-flex items-center gap-1.5">
                          {s.status === "active" && s.transport === "livekit" && (
                            <button
                              onClick={() => handleToggleRecording(s)}
                              className={`inline-flex items-center gap-1 rounded px-2.5 py-1 ${
                                isRec
                                  ? "bg-amber-500/20 text-amber-300 hover:bg-amber-500/30"
                                  : "bg-indigo-500/15 text-indigo-300 hover:bg-indigo-500/25"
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
                              className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2.5 py-1 text-rose-300 hover:bg-rose-500/25"
                            >
                              <Square className="h-3 w-3" /> Stop
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                    {isOpen && (
                      <tr className="bg-slate-950/80">
                        <td colSpan={8} className="px-6 py-4">
                          <div className="grid grid-cols-2 gap-3 text-[11px] sm:grid-cols-4">
                            <div>
                              <span className="text-slate-500">Namespace:</span>{" "}
                              <span className="font-mono text-indigo-300">{s.namespace}</span>
                            </div>
                            <div>
                              <span className="text-slate-500">Revision:</span>{" "}
                              <span className="font-mono text-slate-300">{s.revision}</span>
                            </div>
                            <div>
                              <span className="text-slate-500">Claim Type:</span>{" "}
                              <span className="font-mono text-emerald-300">
                                {String(meta.claimType || "—")}
                              </span>
                            </div>
                            <div>
                              <span className="text-slate-500">Room:</span>{" "}
                              <span className="font-mono text-slate-300">
                                {String(meta.roomName || "—")}
                              </span>
                            </div>
                            <div>
                              <span className="text-slate-500">TTFB / TTFA:</span>{" "}
                              <span className="font-mono text-sky-300">
                                {meta.ttfbMs != null ? `${meta.ttfbMs}ms` : "—"} /{" "}
                                {meta.ttfaMs != null ? `${meta.ttfaMs}ms` : "—"}
                              </span>
                            </div>
                            <div>
                              <span className="text-slate-500">LLM Tokens:</span>{" "}
                              <span className="font-mono text-slate-200">
                                {meta.llmTokens != null ? String(meta.llmTokens) : "—"}
                              </span>
                            </div>
                            <div>
                              <span className="text-slate-500">TTS Chars:</span>{" "}
                              <span className="font-mono text-slate-200">
                                {meta.ttsChars != null ? String(meta.ttsChars) : "—"}
                              </span>
                            </div>
                            <div>
                              <span className="text-slate-500">Exit Reason:</span>{" "}
                              <span className="font-mono text-amber-300">
                                {s.exitReason || "—"}
                              </span>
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
  );
}
