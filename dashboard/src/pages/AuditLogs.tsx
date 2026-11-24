import React, { useCallback, useEffect, useState } from "react";
import { Download, FileText, RefreshCw } from "lucide-react";
import { api, type AuditLogEntry } from "../api/client";

export function AuditLogs() {
  const [rows, setRows] = useState<AuditLogEntry[]>([]);
  const [actionFilter, setActionFilter] = useState("");
  const [actorFilter, setActorFilter] = useState("");
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const data = await api.listAuditLogs({
        action: actionFilter.trim() || undefined,
        actor: actorFilter.trim() || undefined,
        limit: 200
      });
      setRows(data);
      setError(null);
    } catch (err) {
      setError(String(err));
    }
  }, [actionFilter, actorFilter]);

  useEffect(() => {
    load();
  }, [load]);

  async function handleExport(format: "csv" | "json") {
    try {
      const blob = await api.exportAuditLogs(format);
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `pipecat-audit-logs.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      setError(String(err));
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-white">Immutable Audit Logs</h1>
          <p className="text-xs text-slate-400">
            SOC 2 / HIPAA control-plane activity ledger (secret values are never logged). Also
            streamed as JSON to SIEM stdout.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => handleExport("csv")}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
          >
            <Download className="h-3.5 w-3.5" /> Export CSV
          </button>
          <button
            onClick={() => handleExport("json")}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-800"
          >
            <FileText className="h-3.5 w-3.5" /> Export JSON
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
          {error}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-3">
        <input
          placeholder="Filter action (e.g. api_key.create, agent.upsert)"
          value={actionFilter}
          onChange={(e) => setActionFilter(e.target.value)}
          className="w-72 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
        />
        <input
          placeholder="Filter actor email"
          value={actorFilter}
          onChange={(e) => setActorFilter(e.target.value)}
          className="w-56 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
        />
        <button
          onClick={load}
          className="inline-flex items-center gap-1.5 rounded-lg bg-slate-800 px-3 py-1.5 text-xs text-slate-200 hover:bg-slate-700"
        >
          <RefreshCw className="h-3.5 w-3.5" /> Apply
        </button>
      </div>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 bg-slate-950/60 text-slate-400">
            <tr>
              <th className="px-4 py-3 font-medium">Timestamp</th>
              <th className="px-4 py-3 font-medium">Actor</th>
              <th className="px-4 py-3 font-medium">Action</th>
              <th className="px-4 py-3 font-medium">Resource</th>
              <th className="px-4 py-3 font-medium">Outcome</th>
              <th className="px-4 py-3 font-medium">IP</th>
              <th className="px-4 py-3 font-medium">Details</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {rows.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-4 py-8 text-center text-slate-500">
                  No audit events recorded yet.
                </td>
              </tr>
            ) : (
              rows.map((r) => (
                <tr key={r.id} className="hover:bg-slate-800/30">
                  <td className="px-4 py-3 font-mono text-[11px] text-slate-400">
                    {new Date(r.timestamp).toLocaleString()}
                  </td>
                  <td className="px-4 py-3">
                    <div className="text-slate-200">{r.actorEmail}</div>
                    <div className="text-[10px] uppercase text-slate-500">
                      {r.actorRole} • {r.authType}
                    </div>
                  </td>
                  <td className="px-4 py-3 font-mono text-sky-300">{r.action}</td>
                  <td className="px-4 py-3 font-mono text-slate-300">
                    {r.resourceType}
                    {r.resourceId ? `:${r.resourceId}` : ""}
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                        r.outcome === "success"
                          ? "bg-emerald-500/15 text-emerald-300"
                          : "bg-rose-500/15 text-rose-300"
                      }`}
                    >
                      {r.outcome}
                    </span>
                  </td>
                  <td className="px-4 py-3 font-mono text-[11px] text-slate-400">
                    {r.ipAddress || "-"}
                  </td>
                  <td className="max-w-xs truncate px-4 py-3 font-mono text-[11px] text-slate-400">
                    {JSON.stringify(r.details)}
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
