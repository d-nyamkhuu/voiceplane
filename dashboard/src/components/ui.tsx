import React, { useEffect, useState } from "react";
import { Check, Copy, Eye, EyeOff, Lock, Plus, RefreshCw, Trash2, X } from "lucide-react";
import type { SecretSetSummary, UserRole } from "../api/client";
import { ROLE_LEVEL } from "../auth/permissions";

export interface OrgOption {
  label: string;
  namespace: string;
}

/* ---------- Slide-Over Drawer (Right-edge) ---------- */

export function SlideOverDrawer({
  open,
  title,
  subtitle,
  onClose,
  footer,
  widthClass = "max-w-lg",
  children
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  footer?: React.ReactNode;
  widthClass?: string;
  children: React.ReactNode;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div
        className="fixed inset-0 bg-slate-900/20 backdrop-blur-[1px] transition-opacity"
        onClick={onClose}
      />
      <div
        className={`relative z-10 flex h-full w-full ${widthClass} flex-col border-l border-slate-200 bg-white shadow-2xl`}
      >
        <div className="flex items-start justify-between border-b border-slate-200 px-6 py-4">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-slate-900">{title}</h2>
            {subtitle && <p className="mt-0.5 text-xs text-slate-500">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close panel"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-6 py-5">{children}</div>
        {footer && (
          <div className="flex items-center justify-end gap-2.5 border-t border-slate-200 bg-slate-50/80 px-6 py-3.5">
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}

/* ---------- Centered Modal Dialog ---------- */

export function Modal({
  open,
  title,
  subtitle,
  onClose,
  footer,
  maxWidth = "max-w-xl",
  children
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  footer?: React.ReactNode;
  maxWidth?: string;
  children: React.ReactNode;
}) {
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="fixed inset-0 bg-slate-900/25 backdrop-blur-[1px]"
        onClick={onClose}
      />
      <div
        className={`relative z-10 flex max-h-[90vh] w-full ${maxWidth} flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl`}
      >
        <div className="flex items-start justify-between border-b border-slate-200 px-6 py-4">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-slate-900">{title}</h2>
            {subtitle && <p className="mt-0.5 text-xs text-slate-500">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
            aria-label="Close modal"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-6 py-5">{children}</div>
        {footer && (
          <div className="flex items-center justify-end gap-2.5 border-t border-slate-200 bg-slate-50/80 px-6 py-3.5">
            {footer}
          </div>
        )}
      </div>
    </div>
  );
}

/* ---------- Destructive Confirmation Modal ---------- */

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel = "Delete",
  busy = false,
  onConfirm,
  onCancel
}: {
  open: boolean;
  title: string;
  description: string;
  confirmLabel?: string;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Modal
      open={open}
      title={title}
      onClose={onCancel}
      maxWidth="max-w-md"
      footer={
        <>
          <button
            type="button"
            onClick={onCancel}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={onConfirm}
            disabled={busy}
            className="rounded-lg bg-rose-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-rose-700 disabled:opacity-50"
          >
            {busy ? "Working..." : confirmLabel}
          </button>
        </>
      }
    >
      <p className="text-sm leading-relaxed text-slate-600">{description}</p>
    </Modal>
  );
}

/* ---------- Cluster-Wide Read-Only Guardrail Banner ---------- */

export function ScopeGuardBanner({
  message,
  organizations,
  onSwitchOrg
}: {
  message: string;
  organizations: OrgOption[];
  onSwitchOrg: (ns: string) => void;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs text-amber-900">
      <div className="flex items-center gap-2.5">
        <Lock className="h-4 w-4 shrink-0 text-amber-600" />
        <span>
          <strong className="font-semibold">Cluster-wide read-only view</strong> — {message}
        </span>
      </div>
      {organizations.length > 0 && (
        <select
          defaultValue=""
          onChange={(e) => {
            if (e.target.value) onSwitchOrg(e.target.value);
          }}
          className="rounded-lg border border-amber-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-800 shadow-2xs focus:border-indigo-500 focus:outline-none"
        >
          <option value="" disabled>
            Switch Org...
          </option>
          {organizations.map((org) => (
            <option key={org.namespace} value={org.namespace}>
              {org.label}
            </option>
          ))}
        </select>
      )}
    </div>
  );
}

/* ---------- Role Selector Cards (Polar Enterprise pattern) ---------- */

const ROLE_OPTIONS: Array<{
  value: UserRole;
  label: string;
  desc: string;
  sysAdminOnly?: boolean;
}> = [
  {
    value: "viewer",
    label: "Viewer",
    desc: "Read-only access to agents, sessions, and logs"
  },
  {
    value: "operator",
    label: "Operator",
    desc: "Deploy & scale agents, run sessions, manage secrets"
  },
  {
    value: "admin",
    label: "Org Admin",
    desc: "Manage team members, API keys, and org resources"
  },
  {
    value: "system_admin",
    label: "System Admin",
    desc: "Cluster-wide orgs, SIP trunks, and audit exports",
    sysAdminOnly: true
  }
];

export function RoleSelectorCards({
  value,
  onChange,
  includeSystemAdmin = true,
  maxRole
}: {
  value: UserRole;
  onChange: (role: UserRole) => void;
  includeSystemAdmin?: boolean;
  maxRole?: UserRole;
}) {
  const effectiveMax: UserRole = maxRole ?? (includeSystemAdmin ? "system_admin" : "admin");
  const maxLevel = ROLE_LEVEL[effectiveMax] ?? ROLE_LEVEL.admin;
  const options = ROLE_OPTIONS.filter((r) => (ROLE_LEVEL[r.value] ?? 99) <= maxLevel);
  return (
    <div
      className={`grid grid-cols-1 gap-2.5 ${
        options.length === 4 || options.length === 2 ? "sm:grid-cols-2" : "sm:grid-cols-3"
      }`}
    >
      {options.map((opt) => {
        const selected = value === opt.value;
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => onChange(opt.value)}
            className={`flex flex-col items-start rounded-xl border p-3 text-left transition ${
              selected
                ? "border-indigo-600 bg-indigo-50/40 ring-1 ring-indigo-600"
                : "border-slate-200 bg-white hover:border-slate-300 hover:bg-slate-50/60"
            }`}
          >
            <div className="flex items-center gap-2">
              <span
                className={`flex h-3.5 w-3.5 items-center justify-center rounded-full border ${
                  selected ? "border-indigo-600 bg-indigo-600" : "border-slate-300 bg-white"
                }`}
              >
                {selected && <span className="h-1.5 w-1.5 rounded-full bg-white" />}
              </span>
              <span className="text-xs font-semibold text-slate-900">{opt.label}</span>
            </div>
            <span className="mt-1.5 text-[11px] leading-snug text-slate-500">{opt.desc}</span>
          </button>
        );
      })}
    </div>
  );
}

/* ---------- Multi-Select Organization Namespace Chips ---------- */

export function OrgChipsPicker({
  selected,
  organizations,
  allowWildcard = false,
  onChange
}: {
  selected: string[];
  organizations: OrgOption[];
  allowWildcard?: boolean;
  onChange: (next: string[]) => void;
}) {
  const allOptions: OrgOption[] = [
    ...(allowWildcard ? [{ label: "* (All Organizations)", namespace: "*" }] : []),
    ...organizations
  ];
  const available = allOptions.filter((o) => !selected.includes(o.namespace));

  function addNs(ns: string) {
    if (!ns) return;
    if (ns === "*") {
      onChange(["*"]);
      return;
    }
    const withoutWildcard = selected.filter((s) => s !== "*");
    if (!withoutWildcard.includes(ns)) {
      onChange([...withoutWildcard, ns]);
    }
  }

  function removeNs(ns: string) {
    onChange(selected.filter((s) => s !== ns));
  }

  return (
    <div className="space-y-2">
      <div className="flex min-h-[40px] flex-wrap items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5">
        {selected.length === 0 && (
          <span className="text-xs text-slate-400">Select one or more organizations...</span>
        )}
        {selected.map((ns) => (
          <span
            key={ns}
            className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-800"
          >
            {ns === "*" ? "* (all)" : ns}
            <button
              type="button"
              onClick={() => removeNs(ns)}
              className="rounded p-0.5 text-slate-400 hover:bg-slate-200 hover:text-slate-700"
              aria-label={`Remove ${ns}`}
            >
              <X className="h-3 w-3" />
            </button>
          </span>
        ))}
        {available.length > 0 && (
          <select
            value=""
            onChange={(e) => addNs(e.target.value)}
            className="ml-auto bg-transparent text-xs text-slate-600 focus:outline-none"
          >
            <option value="">+ Add org</option>
            {available.map((o) => (
              <option key={o.namespace} value={o.namespace}>
                {o.label}
              </option>
            ))}
          </select>
        )}
      </div>
    </div>
  );
}

/* ---------- Monospace Copy Chip ---------- */

export function CopyChip({ value, display }: { value: string; display?: string }) {
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      // clipboard unavailable
    }
  }

  return (
    <span className="inline-flex items-center gap-1.5 rounded-md border border-slate-200 bg-slate-100/80 px-2 py-0.5 font-mono text-xs text-slate-700">
      <span className="truncate">{display ?? value}</span>
      <button
        type="button"
        onClick={handleCopy}
        className="text-slate-400 transition hover:text-indigo-600"
        title="Copy to clipboard"
      >
        {copied ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
      </button>
    </span>
  );
}

/* ---------- Segmented Pool Capacity Bar (Warm / Active / Draining / Pending) ---------- */

export function SegmentedPoolBar({
  warm,
  active,
  draining,
  pending,
  max
}: {
  warm: number;
  active: number;
  draining: number;
  pending: number;
  max: number;
}) {
  const denom = Math.max(max, warm + active + draining + pending, 1);
  const pct = (n: number) => `${Math.min(100, (n / denom) * 100)}%`;
  const used = warm + active + draining + pending;

  return (
    <div className="flex items-center gap-2.5">
      <div className="flex h-2 w-28 overflow-hidden rounded-full bg-slate-100 ring-1 ring-inset ring-slate-200/80">
        {warm > 0 && (
          <div style={{ width: pct(warm) }} className="bg-emerald-500" title={`Warm: ${warm}`} />
        )}
        {active > 0 && (
          <div style={{ width: pct(active) }} className="bg-indigo-600" title={`Active: ${active}`} />
        )}
        {draining > 0 && (
          <div
            style={{ width: pct(draining) }}
            className="bg-amber-500"
            title={`Draining: ${draining}`}
          />
        )}
        {pending > 0 && (
          <div
            style={{ width: pct(pending) }}
            className="bg-violet-400"
            title={`Pending: ${pending}`}
          />
        )}
      </div>
      <span className="font-mono text-xs text-slate-600 tabular-nums">
        {used} / {max}
      </span>
    </div>
  );
}

/* ---------- Cluster-Backed Secret Multi-Select Picker ---------- */

export function SecretMultiPicker({
  label,
  helperText,
  selected,
  options,
  loading = false,
  emptyText = "No secrets found in this namespace.",
  placeholder = "Select a cluster secret to attach...",
  allowCustom = true,
  onRefresh,
  onCreateHint,
  onChange
}: {
  label: string;
  helperText?: string;
  selected: string[];
  options: SecretSetSummary[];
  loading?: boolean;
  emptyText?: string;
  placeholder?: string;
  allowCustom?: boolean;
  onRefresh?: () => void;
  onCreateHint?: () => void;
  onChange: (next: string[]) => void;
}) {
  const [showCustom, setShowCustom] = useState(false);
  const [customVal, setCustomVal] = useState("");
  const available = options.filter((s) => !selected.includes(s.name));
  const optionByName = new Map(options.map((o) => [o.name, o]));

  function addName(name: string) {
    const clean = name.trim();
    if (!clean || selected.includes(clean)) return;
    onChange([...selected, clean]);
  }

  return (
    <div className="space-y-1.5 text-xs">
      <div className="flex items-center justify-between gap-2">
        <span className="font-semibold text-slate-800">{label}</span>
        <div className="flex items-center gap-2">
          {onRefresh && (
            <button
              type="button"
              onClick={onRefresh}
              disabled={loading}
              className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-indigo-600 disabled:opacity-50"
              title="Refresh secrets from Kubernetes cluster"
            >
              <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} />
              {loading ? "Syncing..." : "Refresh"}
            </button>
          )}
          {allowCustom && (
            <button
              type="button"
              onClick={() => setShowCustom((v) => !v)}
              className="text-[11px] font-medium text-indigo-600 hover:text-indigo-700"
            >
              {showCustom ? "Hide custom" : "+ Custom name"}
            </button>
          )}
        </div>
      </div>

      {/* Selected chips */}
      {selected.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {selected.map((name) => {
            const meta = optionByName.get(name);
            return (
              <span
                key={name}
                className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50/70 px-2.5 py-1 font-mono text-[11px] font-medium text-indigo-800"
              >
                <span>{name}</span>
                {meta && meta.managed === false && (
                  <span className="rounded bg-white/80 px-1 py-0.2 font-sans text-[9px] font-semibold text-slate-600 uppercase">
                    External
                  </span>
                )}
                <button
                  type="button"
                  onClick={() => onChange(selected.filter((x) => x !== name))}
                  className="text-indigo-400 hover:text-indigo-800"
                  aria-label={`Remove ${name}`}
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            );
          })}
        </div>
      )}

      {/* Cluster Dropdown */}
      {available.length > 0 ? (
        <select
          value=""
          onChange={(e) => {
            if (e.target.value) addName(e.target.value);
          }}
          className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-800 focus:border-indigo-500 focus:outline-none"
        >
          <option value="">{placeholder}</option>
          {available.map((s) => {
            const keyInfo =
              s.type === "kubernetes.io/dockerconfigjson"
                ? "registry credentials"
                : `${s.keys.length} key${s.keys.length === 1 ? "" : "s"}`;
            const origin = s.managed === false ? " · external" : "";
            return (
              <option key={s.name} value={s.name}>
                {s.name} ({keyInfo}
                {origin})
              </option>
            );
          })}
        </select>
      ) : (
        <div className="flex items-center justify-between rounded-lg border border-dashed border-slate-300 bg-slate-50/70 px-3 py-2 text-[11px] text-slate-500">
          <span>
            {loading
              ? "Querying cluster secrets..."
              : selected.length > 0
                ? "All cluster secrets in this namespace are attached."
                : emptyText}
          </span>
          {onCreateHint && options.length === 0 && !loading && (
            <button
              type="button"
              onClick={onCreateHint}
              className="ml-2 shrink-0 font-semibold text-indigo-600 hover:text-indigo-700"
            >
              Create Secret →
            </button>
          )}
        </div>
      )}

      {/* Optional custom name entry for external/uncreated secrets */}
      {showCustom && (
        <div className="flex gap-2 pt-0.5">
          <input
            value={customVal}
            onChange={(e) => setCustomVal(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && customVal.trim()) {
                e.preventDefault();
                addName(customVal);
                setCustomVal("");
              }
            }}
            placeholder="k8s-secret-name"
            className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
          />
          <button
            type="button"
            onClick={() => {
              if (customVal.trim()) {
                addName(customVal);
                setCustomVal("");
              }
            }}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 hover:bg-slate-50"
          >
            Add
          </button>
        </div>
      )}

      {helperText && <p className="text-[11px] text-slate-500">{helperText}</p>}
    </div>
  );
}

/* ---------- Structured Key / Value Pair Editor ---------- */

export interface KeyValueRow {
  key: string;
  value: string;
}

export function KeyValueEditor({
  label,
  rows,
  onChange,
  keyPlaceholder = "ENV_KEY",
  valuePlaceholder = "value",
  maskValues = false,
  addLabel = "Add Variable"
}: {
  label: string;
  rows: KeyValueRow[];
  onChange: (next: KeyValueRow[]) => void;
  keyPlaceholder?: string;
  valuePlaceholder?: string;
  maskValues?: boolean;
  addLabel?: string;
}) {
  const [revealed, setRevealed] = useState<Record<number, boolean>>({});

  function updateRow(idx: number, field: "key" | "value", val: string) {
    onChange(rows.map((r, i) => (i === idx ? { ...r, [field]: val } : r)));
  }

  function removeRow(idx: number) {
    onChange(rows.filter((_, i) => i !== idx));
  }

  function addRow() {
    onChange([...rows, { key: "", value: "" }]);
  }

  return (
    <div className="space-y-2 text-xs">
      <div className="flex items-center justify-between">
        <span className="font-semibold text-slate-800">{label}</span>
        <button
          type="button"
          onClick={addRow}
          className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] font-semibold text-indigo-600 hover:border-indigo-300 hover:bg-indigo-50/40"
        >
          <Plus className="h-3 w-3" /> {addLabel}
        </button>
      </div>

      {rows.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-300 bg-slate-50/70 px-3 py-2.5 text-[11px] text-slate-500">
          No entries configured. Click <strong>{addLabel}</strong> to add one.
        </div>
      ) : (
        <div className="space-y-2">
          {rows.map((row, idx) => {
            const isShown = !maskValues || Boolean(revealed[idx]);
            return (
              <div key={idx} className="flex items-center gap-2">
                <input
                  value={row.key}
                  onChange={(e) => updateRow(idx, "key", e.target.value)}
                  placeholder={keyPlaceholder}
                  className="w-2/5 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
                <div className="relative flex-1">
                  <input
                    type={isShown ? "text" : "password"}
                    value={row.value}
                    onChange={(e) => updateRow(idx, "value", e.target.value)}
                    placeholder={valuePlaceholder}
                    className={`w-full rounded-lg border border-slate-300 bg-white py-1.5 pl-2.5 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none ${
                      maskValues ? "pr-8" : "pr-2.5"
                    }`}
                  />
                  {maskValues && (
                    <button
                      type="button"
                      tabIndex={-1}
                      onClick={() => setRevealed((p) => ({ ...p, [idx]: !p[idx] }))}
                      className="absolute top-1/2 right-2 -translate-y-1/2 text-slate-400 hover:text-slate-700"
                    >
                      {isShown ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                    </button>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => removeRow(idx)}
                  className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                  title="Remove row"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
