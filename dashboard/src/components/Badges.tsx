import React from "react";

const STATE_STYLES: Record<string, string> = {
  warm: "bg-emerald-50 text-emerald-700 border-emerald-200",
  active: "bg-indigo-50 text-indigo-700 border-indigo-200",
  draining: "bg-amber-50 text-amber-800 border-amber-200",
  pending: "bg-violet-50 text-violet-700 border-violet-200",
  terminated: "bg-slate-100 text-slate-600 border-slate-200",
  completed: "bg-emerald-50 text-emerald-700 border-emerald-200",
  error: "bg-rose-50 text-rose-700 border-rose-200",
  failed: "bg-rose-50 text-rose-700 border-rose-200",
  cancelled: "bg-slate-100 text-slate-600 border-slate-200",
  Ready: "bg-emerald-50 text-emerald-700 border-emerald-200",
  Healthy: "bg-emerald-50 text-emerald-700 border-emerald-200",
  Scaling: "bg-violet-50 text-violet-700 border-violet-200",
  Draining: "bg-amber-50 text-amber-800 border-amber-200",
  Pending: "bg-slate-100 text-slate-600 border-slate-200"
};

const DOT_STYLES: Record<string, string> = {
  warm: "bg-emerald-500",
  active: "bg-indigo-500",
  draining: "bg-amber-500",
  pending: "bg-violet-500",
  terminated: "bg-slate-400",
  completed: "bg-emerald-500",
  error: "bg-rose-500",
  failed: "bg-rose-500",
  cancelled: "bg-slate-400",
  Ready: "bg-emerald-500",
  Healthy: "bg-emerald-500",
  Scaling: "bg-violet-500",
  Draining: "bg-amber-500",
  Pending: "bg-slate-400"
};

export function StatusBadge({ status }: { status: string }) {
  const cls = STATE_STYLES[status] ?? "bg-slate-100 text-slate-700 border-slate-200";
  const dot = DOT_STYLES[status] ?? "bg-slate-400";
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium capitalize ${cls}`}
    >
      <span className={`h-1.5 w-1.5 rounded-full ${dot}`} />
      {status}
    </span>
  );
}
