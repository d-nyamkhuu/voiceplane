import React from "react";
import { Square } from "lucide-react";
import { api, type SessionRecord } from "../api/client";
import { StatusBadge } from "../components/Badges";

interface Props {
  sessions: SessionRecord[];
  onRefresh: () => void;
}

export function Sessions({ sessions, onRefresh }: Props) {
  async function handleStop(sessionId: string) {
    await api.stopSession(sessionId);
    onRefresh();
  }

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-lg font-semibold text-white">Session Ledger</h1>
        <p className="text-xs text-slate-400">
          Metadata-only session telemetry (no conversational audio or PII stored).
        </p>
      </div>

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
              <th className="px-4 py-3 text-right font-medium">Action</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {sessions.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                  No sessions recorded yet. Start one from the Playground or via{" "}
                  <code>POST /v1/public/&#123;agent&#125;/start</code>.
                </td>
              </tr>
            ) : (
              sessions.map((s) => (
                <tr key={s.sessionId} className="hover:bg-slate-800/30">
                  <td className="px-4 py-3 font-mono text-slate-200">{s.sessionId.slice(0, 12)}</td>
                  <td className="px-4 py-3 font-medium text-white">{s.agentName}</td>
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
                    {s.status === "active" && (
                      <button
                        onClick={() => handleStop(s.sessionId)}
                        className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2.5 py-1 text-rose-300 hover:bg-rose-500/25"
                      >
                        <Square className="h-3 w-3" /> Stop
                      </button>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
