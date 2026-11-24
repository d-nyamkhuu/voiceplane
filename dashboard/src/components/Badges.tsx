import React from "react";

const STATE_STYLES: Record<string, string> = {
  warm: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  active: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  draining: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  pending: "bg-purple-500/15 text-purple-300 border-purple-500/30",
  terminated: "bg-slate-700/40 text-slate-400 border-slate-600/40",
  completed: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  error: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  cancelled: "bg-slate-700/40 text-slate-300 border-slate-600/40",
  Ready: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  Scaling: "bg-purple-500/15 text-purple-300 border-purple-500/30",
  Draining: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  Pending: "bg-slate-700/40 text-slate-300 border-slate-600/40"
};

export function StatusBadge({ status }: { status: string }) {
  const cls =
    STATE_STYLES[status] ?? "bg-slate-800 text-slate-300 border-slate-700";
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium capitalize ${cls}`}
    >
      <span className="h-1.5 w-1.5 rounded-full bg-current" />
      {status}
    </span>
  );
}
