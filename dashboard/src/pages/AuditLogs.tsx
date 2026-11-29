import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Copy, Download, Eye, FileText, RefreshCw, Search } from "lucide-react";
import { api, formatApiError, getActiveNamespace, type AuditLogEntry } from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  EmptyState,
  SlideOverDrawer,
  TableSkeleton,
  formatShortDateTime
} from "../components/ui";
import { useCopyFeedback } from "../hooks/useCopyFeedback";

const COMMON_ACTIONS = [
  "agent.upsert",
  "agent.scale",
  "agent.delete",
  "api_key.create",
  "api_key.revoke",
  "secret.upsert",
  "secret.delete",
  "user.create",
  "user.update",
  "webhook.create"
];

export function AuditLogs({
  activeNs,
  isSystemAdmin = true
}: {
  activeNs?: string;
  isSystemAdmin?: boolean;
} = {}) {
  const toast = useToast();
  const resolvedNs = activeNs ?? getActiveNamespace();
  const scopedNamespace = !isSystemAdmin && resolvedNs && resolvedNs !== "*" ? resolvedNs : undefined;
  const [rows, setRows] = useState<AuditLogEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [actionFilter, setActionFilter] = useState("");
  const [actorFilter, setActorFilter] = useState("");
  const [debouncedAction, setDebouncedAction] = useState("");
  const [debouncedActor, setDebouncedActor] = useState("");
  const [outcomeFilter, setOutcomeFilter] = useState<"all" | "success" | "failed">("all");
  const [exporting, setExporting] = useState<"csv" | "json" | null>(null);
  const [inspectRow, setInspectRow] = useState<AuditLogEntry | null>(null);
  const { copied: copiedJson, copy: copyJson, reset: resetCopiedJson } = useCopyFeedback();
  const [error, setError] = useState<string | null>(null);
  const loadReqIdRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    const id = setTimeout(() => {
      setDebouncedAction(actionFilter.trim());
      setDebouncedActor(actorFilter.trim());
    }, 300);
    return () => clearTimeout(id);
  }, [actionFilter, actorFilter]);

  const load = useCallback(
    async (manual = false) => {
      loadAbortRef.current?.abort();
      const controller = new AbortController();
      loadAbortRef.current = controller;
      const reqId = ++loadReqIdRef.current;
      if (manual) setRefreshing(true);
      try {
        const data = await api.listAuditLogs(
          {
            action: debouncedAction || undefined,
            actor: debouncedActor || undefined,
            ...(scopedNamespace ? { namespace: scopedNamespace } : {}),
            limit: 200
          },
          controller.signal
        );
        if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
        setRows(data);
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
        if (reqId === loadReqIdRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [debouncedAction, debouncedActor, scopedNamespace]
  );

  useEffect(() => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    const reqId = ++loadReqIdRef.current;
    void api
      .listAuditLogs(
        {
          action: debouncedAction || undefined,
          actor: debouncedActor || undefined,
          ...(scopedNamespace ? { namespace: scopedNamespace } : {}),
          limit: 200
        },
        controller.signal
      )
      .then((data) => {
        if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
        setRows(data);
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
        if (reqId === loadReqIdRef.current) {
          setLoading(false);
          setRefreshing(false);
        }
      });
    return () => {
      controller.abort();
      loadReqIdRef.current += 1;
    };
  }, [debouncedAction, debouncedActor, scopedNamespace]);

  async function handleExport(format: "csv" | "json") {
    setExporting(format);
    try {
      const blob = await api.exportAuditLogs(format, {
        action: debouncedAction || undefined,
        actor: debouncedActor || undefined,
        ...(scopedNamespace ? { namespace: scopedNamespace } : {})
      });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `voiceplane-audit-logs.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast.success(`Exported audit logs (${format.toUpperCase()})`);
    } catch (err) {
      toast.error("Export failed", formatApiError(err));
    } finally {
      setExporting(null);
    }
  }

  const filteredRows = rows.filter((r) => {
    if (outcomeFilter === "success") return r.outcome === "success";
    if (outcomeFilter === "failed") return r.outcome !== "success";
    return true;
  });

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Audit Logs</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            {scopedNamespace
              ? `Immutable SOC 2 / HIPAA activity ledger scoped to ${scopedNamespace} (secret values are never logged).`
              : "Immutable SOC 2 / HIPAA control-plane activity ledger (secret values are never logged)."}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            disabled={exporting !== null}
            onClick={() => void handleExport("csv")}
            className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-2xs hover:bg-slate-50 disabled:opacity-50"
          >
            <Download className="h-3.5 w-3.5" />
            {exporting === "csv" ? "Exporting..." : "Export CSV"}
          </button>
          <button
            type="button"
            disabled={exporting !== null}
            onClick={() => void handleExport("json")}
            className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-medium text-slate-700 shadow-2xs hover:bg-slate-50 disabled:opacity-50"
          >
            <FileText className="h-3.5 w-3.5" />
            {exporting === "json" ? "Exporting..." : "Export JSON"}
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="relative w-64">
            <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              list="audit-action-suggestions"
              aria-label="Filter by action"
              placeholder="Filter action (e.g. agent.upsert)"
              value={actionFilter}
              onChange={(e) => setActionFilter(e.target.value)}
              className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
            />
            <datalist id="audit-action-suggestions">
              {COMMON_ACTIONS.map((a) => (
                <option key={a} value={a} />
              ))}
            </datalist>
          </div>
          <input
            aria-label="Filter by actor email"
            placeholder="Filter actor email..."
            value={actorFilter}
            onChange={(e) => setActorFilter(e.target.value)}
            className="w-52 rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
          />
          <button
            type="button"
            onClick={() => void load(true)}
            disabled={refreshing}
            className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 text-xs font-medium text-slate-700 shadow-2xs hover:bg-slate-50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} /> Refresh
          </button>
        </div>

        <div className="inline-flex rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
          {(
            [
              { id: "all", label: "All" },
              { id: "success", label: "Success" },
              { id: "failed", label: "Denied / Error" }
            ] as const
          ).map((o) => (
            <button
              key={o.id}
              type="button"
              onClick={() => setOutcomeFilter(o.id)}
              aria-pressed={outcomeFilter === o.id}
              className={`whitespace-nowrap rounded-md px-2.5 py-1 font-medium transition ${
                outcomeFilter === o.id
                  ? "bg-indigo-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>
      </div>

      {loading ? (
        <TableSkeleton rows={5} cols={7} />
      ) : filteredRows.length === 0 ? (
        <EmptyState
          icon={FileText}
          title="No audit events match this filter"
          description="Control-plane mutations, logins, and access denials are recorded here automatically."
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="whitespace-nowrap px-4 py-3">Timestamp</th>
                  <th className="whitespace-nowrap px-4 py-3">Actor</th>
                  <th className="whitespace-nowrap px-4 py-3">Action</th>
                  <th className="whitespace-nowrap px-4 py-3">Resource</th>
                  <th className="whitespace-nowrap px-4 py-3">Outcome</th>
                  <th className="whitespace-nowrap px-4 py-3">IP</th>
                  <th className="sticky right-0 whitespace-nowrap bg-slate-50 px-4 py-3 text-right shadow-[-8px_0_8px_-8px_rgba(15,23,42,0.12)]">Details</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {filteredRows.map((r) => {
                  const detailKeys = Object.keys(r.details || {});
                  return (
                    <tr key={r.id} className="group transition hover:bg-slate-50">
                      <td
                        title={new Date(r.timestamp).toLocaleString()}
                        className="whitespace-nowrap px-4 py-3 font-mono text-[11px] text-slate-500 tabular-nums"
                      >
                        {formatShortDateTime(r.timestamp)}
                      </td>
                      <td className="whitespace-nowrap px-4 py-3">
                        <div className="font-medium text-slate-900">{r.actorEmail}</div>
                        <div className="text-[10px] text-slate-500 uppercase">
                          {r.actorRole} · {r.authType}
                        </div>
                      </td>
                      <td className="whitespace-nowrap px-4 py-3">
                        <span className="whitespace-nowrap rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-medium text-indigo-700">
                          {r.action}
                        </span>
                      </td>
                      <td className="px-4 py-3">
                        <div className="font-medium text-slate-800">{r.resourceType}</div>
                        {r.resourceId && (
                          <div
                            title={r.resourceId}
                            className="max-w-[200px] truncate font-mono text-[11px] text-slate-500"
                          >
                            {r.resourceId}
                          </div>
                        )}
                      </td>
                      <td className="whitespace-nowrap px-4 py-3">
                        <StatusBadge status={r.outcome} />
                      </td>
                      <td className="whitespace-nowrap px-4 py-3 font-mono text-[11px] text-slate-500">
                        {r.ipAddress || "—"}
                      </td>
                      <td className="sticky right-0 whitespace-nowrap bg-white px-4 py-3 text-right shadow-[-8px_0_8px_-8px_rgba(15,23,42,0.12)] group-hover:bg-slate-50">
                        <button
                          type="button"
                          aria-label={`Inspect ${r.action} on ${r.resourceType}${r.resourceId ? ` ${r.resourceId}` : ""}`}
                          onClick={() => {
                            resetCopiedJson();
                            setInspectRow(r);
                          }}
                          className="inline-flex h-7 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                        >
                          <Eye className="h-3.5 w-3.5" />
                          Inspect {detailKeys.length > 0 ? `(${detailKeys.length})` : ""}
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Pretty-Printed Audit Event Detail Drawer */}
      <SlideOverDrawer
        open={Boolean(inspectRow)}
        title={inspectRow ? `Audit Event · ${inspectRow.action}` : ""}
        subtitle={
          inspectRow ? `${inspectRow.actorEmail} · ${new Date(inspectRow.timestamp).toLocaleString()}` : undefined
        }
        widthClass="max-w-xl"
        onClose={() => setInspectRow(null)}
        footer={
          inspectRow && (
            <>
              <button
                type="button"
                onClick={() => void copyJson(JSON.stringify(inspectRow, null, 2))}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                {copiedJson ? (
                  <Check className="h-3.5 w-3.5 text-emerald-600" />
                ) : (
                  <Copy className="h-3.5 w-3.5" />
                )}
                {copiedJson ? "Copied JSON" : "Copy JSON"}
              </button>
              <button
                type="button"
                onClick={() => setInspectRow(null)}
                className="rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                Close
              </button>
            </>
          )
        }
      >
        {inspectRow && (
          <div className="space-y-4 text-xs">
            <div className="grid grid-cols-2 gap-3 rounded-xl border border-slate-200 bg-slate-50/70 p-4">
              <div>
                <div className="text-[11px] text-slate-400">Outcome</div>
                <div className="mt-1">
                  <StatusBadge status={inspectRow.outcome} />
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">Client IP</div>
                <div className="mt-1 font-mono text-slate-800">{inspectRow.ipAddress || "—"}</div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">Resource Type</div>
                <div className="mt-1 font-mono text-slate-800">{inspectRow.resourceType}</div>
              </div>
              <div>
                <div className="text-[11px] text-slate-400">Resource ID</div>
                <div className="mt-1 break-all font-mono text-slate-800">
                  {inspectRow.resourceId || "—"}
                </div>
              </div>
            </div>

            <div>
              <div className="mb-1.5 font-semibold text-slate-800">Structured Event Details</div>
              <pre className="overflow-auto rounded-xl border border-slate-200 bg-slate-950 p-4 font-mono text-xs leading-relaxed text-slate-100">
                {JSON.stringify(inspectRow.details || {}, null, 2)}
              </pre>
            </div>
          </div>
        )}
      </SlideOverDrawer>
    </div>
  );
}
