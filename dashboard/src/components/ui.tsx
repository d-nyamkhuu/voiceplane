import React, { useEffect, useId, useRef, useState } from "react";
import {
  Check,
  Copy,
  Eye,
  EyeOff,
  Lock,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X
} from "lucide-react";
import type { SecretSetSummary, UserRole } from "../api/client";
import { ROLE_LEVEL } from "../auth/permissions";
import { useCopyFeedback } from "../hooks/useCopyFeedback";

export interface OrgOption {
  label: string;
  namespace: string;
}

/* ---------- Date / Time Formatting Helpers ---------- */

export function formatShortDateTime(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit"
  });
}

export function formatRelativeTime(iso?: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const diffSec = Math.round((Date.now() - d.getTime()) / 1000);
  if (diffSec < 0) return formatShortDateTime(iso);
  if (diffSec < 45) return "just now";
  const diffMin = Math.round(diffSec / 60);
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 24) return `${diffHr}h ago`;
  const diffDays = Math.round(diffHr / 24);
  if (diffDays < 7) return `${diffDays}d ago`;
  return formatShortDateTime(iso);
}

/* ---------- Shared Dialog Accessibility Hook ---------- */

const openDialogStack: symbol[] = [];
let savedBodyOverflow: string | null = null;

function useDialogA11y(
  open: boolean,
  onClose: () => void,
  containerRef: React.RefObject<HTMLDivElement | null>
) {
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  useEffect(() => {
    if (!open) return;
    const dialogId = Symbol("dialog");
    if (openDialogStack.length === 0) {
      savedBodyOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    openDialogStack.push(dialogId);

    const prevFocused = document.activeElement as HTMLElement | null;

    const focusFirst = () => {
      if (openDialogStack[openDialogStack.length - 1] !== dialogId) return;
      const root = containerRef.current;
      if (!root || root.contains(document.activeElement)) return;
      const isVisible = (el: HTMLElement) => el.offsetParent !== null;
      const target =
        Array.from(root.querySelectorAll<HTMLElement>("[autofocus]")).find(isVisible) ??
        Array.from(
          root.querySelectorAll<HTMLElement>(
            'input:not([disabled]):not([type="hidden"]), textarea:not([disabled]), select:not([disabled])'
          )
        ).find(isVisible) ??
        Array.from(
          root.querySelectorAll<HTMLElement>(
            'button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
          )
        ).find(isVisible);
      target?.focus();
    };
    const raf = requestAnimationFrame(focusFirst);

    const onKey = (e: KeyboardEvent) => {
      if (openDialogStack[openDialogStack.length - 1] !== dialogId) return;
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseRef.current();
        return;
      }
      if (e.key === "Tab" && containerRef.current) {
        const focusable = Array.from(
          containerRef.current.querySelectorAll<HTMLElement>(
            'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          )
        ).filter((el) => el.offsetParent !== null);
        if (focusable.length === 0) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("keydown", onKey);
      const idx = openDialogStack.lastIndexOf(dialogId);
      if (idx !== -1) openDialogStack.splice(idx, 1);
      if (openDialogStack.length === 0 && savedBodyOverflow !== null) {
        document.body.style.overflow = savedBodyOverflow;
        savedBodyOverflow = null;
      }
      if (prevFocused && document.contains(prevFocused) && typeof prevFocused.focus === "function") {
        prevFocused.focus();
      }
    };
  }, [open, containerRef]);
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
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  useDialogA11y(open, onClose, panelRef);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div
        className="fixed inset-0 bg-slate-900/25 backdrop-blur-[1px] transition-opacity"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className={`relative z-10 flex h-full w-full ${widthClass} flex-col border-l border-slate-200 bg-white shadow-2xl`}
      >
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 px-6 py-4">
          <div className="min-w-0">
            <h2 id={titleId} className="truncate text-base font-semibold text-slate-900">
              {title}
            </h2>
            {subtitle && <p className="mt-0.5 truncate text-xs text-slate-500">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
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
  hideHeader = false,
  children
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  onClose: () => void;
  footer?: React.ReactNode;
  maxWidth?: string;
  hideHeader?: boolean;
  children: React.ReactNode;
}) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  useDialogA11y(open, onClose, panelRef);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="fixed inset-0 bg-slate-900/30 backdrop-blur-[1px]"
        onClick={onClose}
        aria-hidden="true"
      />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        className={`relative z-10 flex max-h-[90vh] w-full ${maxWidth} flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-2xl`}
      >
        {hideHeader ? (
          <span id={titleId} className="sr-only">
            {title}
          </span>
        ) : (
          <div className="flex items-start justify-between gap-3 border-b border-slate-200 px-6 py-4">
            <div className="min-w-0">
              <h2 id={titleId} className="text-base font-semibold text-slate-900">
                {title}
              </h2>
              {subtitle && <p className="mt-0.5 text-xs text-slate-500">{subtitle}</p>}
            </div>
            <button
              type="button"
              onClick={onClose}
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-100 hover:text-slate-700"
              aria-label="Close modal"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        )}
        <div className={hideHeader ? "flex-1 overflow-y-auto" : "flex-1 overflow-y-auto px-6 py-5"}>
          {children}
        </div>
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
  warning,
  confirmLabel = "Delete",
  tone = "danger",
  busy = false,
  onConfirm,
  onCancel
}: {
  open: boolean;
  title: string;
  description: string;
  warning?: string;
  confirmLabel?: string;
  tone?: "danger" | "primary";
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Modal
      open={open}
      title={title}
      onClose={busy ? () => {} : onCancel}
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
            className={`rounded-lg px-3.5 py-2 text-xs font-semibold text-white disabled:opacity-50 ${
              tone === "danger"
                ? "bg-rose-600 hover:bg-rose-700"
                : "bg-indigo-600 hover:bg-indigo-700"
            }`}
          >
            {busy ? "Working..." : confirmLabel}
          </button>
        </>
      }
    >
      <div className="space-y-3">
        <p className="text-[13px] leading-relaxed text-slate-600">{description}</p>
        {warning && (
          <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-900">
            {warning}
          </div>
        )}
      </div>
    </Modal>
  );
}

/* ---------- One-Time Secret / Credential Reveal Modal ---------- */

export function OneTimeSecretModal(props: {
  open: boolean;
  title: string;
  subtitle: string;
  secretLabel: string;
  secretValue: string;
  snippets?: Array<{ label: string; code: string }>;
  onClose: () => void;
}) {
  if (!props.open) return null;
  return <OneTimeSecretModalContent key={props.secretValue} {...props} />;
}

function OneTimeSecretModalContent({
  open,
  title,
  subtitle,
  secretLabel,
  secretValue,
  snippets,
  onClose
}: {
  open: boolean;
  title: string;
  subtitle: string;
  secretLabel: string;
  secretValue: string;
  snippets?: Array<{ label: string; code: string }>;
  onClose: () => void;
}) {
  const { copied, copy: copySecret } = useCopyFeedback(1800);
  const { copied: copiedSnippet, copy: copySnippet } = useCopyFeedback(1800);
  const [activeTab, setActiveTab] = useState(0);

  return (
    <Modal
      open={open}
      title={title}
      subtitle={subtitle}
      onClose={onClose}
      maxWidth="max-w-xl"
      footer={
        <button
          type="button"
          onClick={onClose}
          className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
        >
          I&apos;ve saved this secret
        </button>
      }
    >
      <div className="space-y-4">
        <div className="flex items-start gap-2.5 rounded-xl border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
          <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
          <span>
            Copy and store this credential in your password manager or secret store now.{" "}
            <strong className="font-semibold">It will never be displayed again.</strong>
          </span>
        </div>

        <div className="space-y-1.5">
          <div className="text-xs font-semibold text-slate-700">{secretLabel}</div>
          <div className="flex items-center gap-2">
            <code className="flex-1 overflow-x-auto rounded-lg border border-slate-200 bg-slate-50 px-3 py-2.5 font-mono text-xs text-slate-900">
              {secretValue}
            </code>
            <button
              type="button"
              onClick={() => void copySecret(secretValue)}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg bg-emerald-600 px-3.5 py-2.5 text-xs font-semibold text-white hover:bg-emerald-700"
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>

        {snippets && snippets.length > 0 && (
          <div className="space-y-2 pt-1">
            <div className="flex items-center justify-between gap-2">
              <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5 text-xs">
                {snippets.map((s, idx) => (
                  <button
                    key={s.label}
                    type="button"
                    onClick={() => setActiveTab(idx)}
                    className={`rounded-md px-2.5 py-1 font-medium transition ${
                      activeTab === idx
                        ? "bg-white text-slate-900 shadow-2xs"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    {s.label}
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => void copySnippet(snippets[activeTab]?.code || "")}
                className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-indigo-600 hover:bg-indigo-50"
              >
                {copiedSnippet ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                {copiedSnippet ? "Copied" : "Copy snippet"}
              </button>
            </div>
            <pre className="overflow-x-auto rounded-xl border border-slate-200 bg-slate-950 p-3.5 font-mono text-xs leading-relaxed text-slate-100">
              {snippets[activeTab]?.code}
            </pre>
          </div>
        )}
      </div>
    </Modal>
  );
}

/* ---------- Skeletons & Empty State ---------- */

export function KpiSkeleton({ count = 4 }: { count?: number }) {
  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
      {Array.from({ length: count }).map((_, i) => (
        <div
          key={i}
          className="animate-pulse rounded-xl border border-slate-200 bg-white p-5 shadow-2xs"
        >
          <div className="h-3.5 w-24 rounded bg-slate-200" />
          <div className="mt-3 h-8 w-20 rounded bg-slate-200" />
          <div className="mt-2.5 h-3 w-32 rounded bg-slate-100" />
        </div>
      ))}
    </div>
  );
}

export function TableSkeleton({ rows = 4, cols = 6 }: { rows?: number; cols?: number }) {
  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
      <div className="divide-y divide-slate-200/80">
        <div className="flex gap-4 bg-slate-50/80 px-4 py-3">
          {Array.from({ length: cols }).map((_, i) => (
            <div key={i} className="h-3 flex-1 animate-pulse rounded bg-slate-200" />
          ))}
        </div>
        {Array.from({ length: rows }).map((_, r) => (
          <div key={r} className="flex items-center gap-4 px-4 py-4">
            {Array.from({ length: cols }).map((_, c) => (
              <div
                key={c}
                className={`h-3.5 flex-1 animate-pulse rounded ${
                  c === 0 ? "bg-slate-200" : "bg-slate-100"
                }`}
              />
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

export function EmptyState({
  icon: Icon,
  title,
  description,
  action
}: {
  icon: React.ComponentType<{ className?: string }>;
  title: string;
  description: React.ReactNode;
  action?: React.ReactNode;
}) {
  return (
    <div className="rounded-xl border border-dashed border-slate-300 bg-white px-6 py-10 text-center">
      <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-xl bg-slate-100 text-slate-400">
        <Icon className="h-5 w-5" />
      </div>
      <p className="mt-3 text-sm font-semibold text-slate-800">{title}</p>
      <div className="mx-auto mt-1 max-w-md text-xs text-slate-500">{description}</div>
      {action && <div className="mt-4 flex justify-center">{action}</div>}
    </div>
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
          value=""
          onChange={(e) => {
            if (e.target.value) onSwitchOrg(e.target.value);
          }}
          aria-label="Switch active organization"
          className="rounded-lg border border-amber-300 bg-white py-1.5 pl-2.5 text-xs font-medium text-slate-800 shadow-2xs"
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

/* ---------- Role Selector Cards ---------- */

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
    desc: "Manage team members, API keys, SIP trunks, and org audit logs"
  },
  {
    value: "system_admin",
    label: "System Admin",
    desc: "Cluster-wide orgs, quotas, SCIM tokens, SIP trunks, and audit exports",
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
      <div className="flex min-h-[42px] flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5">
        <div className="flex flex-wrap items-center gap-1.5">
          {selected.length === 0 && (
            <span className="text-xs text-slate-400">Select one or more organizations...</span>
          )}
          {selected.map((ns) => (
            <span
              key={ns}
              className="inline-flex items-center gap-1 whitespace-nowrap rounded-md border border-slate-200 bg-slate-100 py-0.5 pr-1 pl-2 font-mono text-xs text-slate-800"
            >
              {ns === "*" ? "* (all)" : ns}
              <button
                type="button"
                onClick={() => removeNs(ns)}
                className="flex h-6 w-6 items-center justify-center rounded text-slate-400 hover:bg-slate-200 hover:text-slate-700"
                aria-label={`Remove ${ns}`}
              >
                <X className="h-3 w-3" />
              </button>
            </span>
          ))}
        </div>
        {available.length > 0 && (
          <select
            value=""
            onChange={(e) => addNs(e.target.value)}
            aria-label="Add organization"
            className="shrink-0 rounded-md border border-slate-200 bg-slate-50 py-1 pl-2 text-xs font-medium text-slate-700 hover:border-slate-300"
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

export function CopyChip({
  value,
  display,
  maxWidthClass = "max-w-full"
}: {
  value: string;
  display?: string;
  maxWidthClass?: string;
}) {
  const { copied, copy } = useCopyFeedback();

  return (
    <span
      title={value}
      className={`inline-flex items-center gap-1 rounded-md border border-slate-200 bg-slate-100/80 py-0.5 pr-0.5 pl-2 font-mono text-xs text-slate-700 ${maxWidthClass}`}
    >
      <span className="truncate">{display ?? value}</span>
      <button
        type="button"
        onClick={() => void copy(value)}
        className="flex h-6 w-6 shrink-0 items-center justify-center rounded text-slate-400 transition hover:bg-white hover:text-indigo-600"
        title="Copy to clipboard"
        aria-label={`Copy ${display ?? value}`}
      >
        {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
      </button>
    </span>
  );
}

/* ---------- Segmented Pool Capacity Bar ---------- */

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
    <div className="flex items-center gap-2 whitespace-nowrap">
      <div className="flex h-2 w-20 shrink-0 overflow-hidden rounded-full bg-slate-100 ring-1 ring-inset ring-slate-200/80">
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
      <span className="shrink-0 whitespace-nowrap font-mono text-xs text-slate-600 tabular-nums">
        {used} / {max}
      </span>
    </div>
  );
}

/* ---------- Code Editor (Line numbers + Tab indent + No mid-line wrap) ---------- */

export function CodeEditor({
  value,
  onChange,
  disabled = false,
  required = false,
  rows = 14,
  placeholder
}: {
  value: string;
  onChange: (next: string) => void;
  disabled?: boolean;
  required?: boolean;
  rows?: number;
  placeholder?: string;
}) {
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const gutterRef = useRef<HTMLDivElement | null>(null);
  const lineCount = Math.max(rows, value.split("\n").length);

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key !== "Tab") return;
    e.preventDefault();
    const el = e.currentTarget;
    const start = el.selectionStart;
    const end = el.selectionEnd;
    if (e.shiftKey) {
      const before = value.slice(0, start);
      const lineStart = before.lastIndexOf("\n") + 1;
      const linePrefix = value.slice(lineStart, start);
      if (linePrefix.startsWith("    ")) {
        const next = value.slice(0, lineStart) + value.slice(lineStart + 4);
        onChange(next);
        requestAnimationFrame(() => {
          el.selectionStart = Math.max(lineStart, start - 4);
          el.selectionEnd = Math.max(lineStart, end - 4);
        });
      }
      return;
    }
    const next = `${value.slice(0, start)}    ${value.slice(end)}`;
    onChange(next);
    requestAnimationFrame(() => {
      el.selectionStart = el.selectionEnd = start + 4;
    });
  }

  return (
    <div className="flex overflow-hidden rounded-lg border border-slate-300 bg-slate-950 font-mono text-xs leading-6">
      <div
        ref={gutterRef}
        aria-hidden="true"
        className="w-10 shrink-0 select-none overflow-hidden border-r border-slate-800 bg-slate-900/70 py-3 pr-2.5 text-right text-[11px] text-slate-500 tabular-nums"
      >
        {Array.from({ length: lineCount }, (_, i) => (
          <div key={i}>{i + 1}</div>
        ))}
      </div>
      <textarea
        ref={textareaRef}
        rows={rows}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={handleKeyDown}
        onScroll={(e) => {
          if (gutterRef.current) gutterRef.current.scrollTop = e.currentTarget.scrollTop;
        }}
        disabled={disabled}
        required={required}
        placeholder={placeholder}
        spellCheck={false}
        wrap="off"
        aria-label="Python bot.py source code"
        className="w-full flex-1 resize-y overflow-x-auto whitespace-pre bg-transparent p-3 font-mono text-xs leading-6 text-slate-100 focus:outline-none disabled:opacity-60"
      />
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
              className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-xs font-medium text-slate-500 hover:bg-slate-100 hover:text-indigo-600 disabled:opacity-50"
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
              className="inline-flex min-h-[26px] items-center rounded px-1.5 text-xs font-medium text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700"
            >
              {showCustom ? "Hide custom" : "+ Custom name"}
            </button>
          )}
        </div>
      </div>

      {selected.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {selected.map((name) => {
            const meta = optionByName.get(name);
            return (
              <span
                key={name}
                className="inline-flex items-center gap-1 whitespace-nowrap rounded-lg border border-indigo-200 bg-indigo-50/70 py-0.5 pr-1 pl-2.5 font-mono text-xs font-medium text-indigo-800"
              >
                <span>{name}</span>
                {meta && meta.managed === false && (
                  <span className="rounded bg-white/80 px-1 py-0.5 font-sans text-[10px] font-semibold text-slate-600 uppercase">
                    External
                  </span>
                )}
                <button
                  type="button"
                  onClick={() => onChange(selected.filter((x) => x !== name))}
                  className="flex h-6 w-6 items-center justify-center rounded text-indigo-400 hover:bg-indigo-100 hover:text-indigo-800"
                  aria-label={`Remove ${name}`}
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            );
          })}
        </div>
      )}

      {available.length > 0 ? (
        <select
          value=""
          onChange={(e) => {
            if (e.target.value) addName(e.target.value);
          }}
          className="w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-800"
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
        <div className="flex items-center justify-between rounded-lg border border-dashed border-slate-300 bg-slate-50/70 px-3 py-2 text-xs text-slate-500">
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
            className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-mono text-xs text-slate-900"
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
  id?: string;
  key: string;
  value: string;
}

let kvRowSeq = 0;
function nextKvRowId(): string {
  kvRowSeq += 1;
  return `kv-${kvRowSeq}`;
}
const fallbackKvRowIds = new WeakMap<KeyValueRow, string>();

function getKvRowKey(row: KeyValueRow): string {
  if (row.id) return row.id;
  let assigned = fallbackKvRowIds.get(row);
  if (!assigned) {
    assigned = nextKvRowId();
    fallbackKvRowIds.set(row, assigned);
  }
  return assigned;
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
  const [revealed, setRevealed] = useState<Record<string, boolean>>({});

  function updateRow(idx: number, field: "key" | "value", val: string) {
    onChange(
      rows.map((r, i) => (i === idx ? { ...r, id: getKvRowKey(r), [field]: val } : r))
    );
  }

  function removeRow(idx: number) {
    const target = rows[idx];
    if (target) {
      const targetKey = getKvRowKey(target);
      setRevealed((prev) => {
        const next = { ...prev };
        delete next[targetKey];
        return next;
      });
    }
    onChange(rows.filter((_, i) => i !== idx));
  }

  function addRow() {
    onChange([...rows, { id: nextKvRowId(), key: "", value: "" }]);
  }

  return (
    <div className="space-y-2 text-xs">
      <div className="flex items-center justify-between">
        <span className="font-semibold text-slate-800">{label}</span>
        <button
          type="button"
          onClick={addRow}
          className="inline-flex min-h-[28px] items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-semibold text-indigo-600 hover:border-indigo-300 hover:bg-indigo-50/40"
        >
          <Plus className="h-3.5 w-3.5" /> {addLabel}
        </button>
      </div>

      {rows.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-300 bg-slate-50/70 px-3 py-2.5 text-xs text-slate-500">
          No entries configured. Click <strong>{addLabel}</strong> to add one.
        </div>
      ) : (
        <div className="space-y-2">
          {rows.map((row, idx) => {
            const rowKey = getKvRowKey(row);
            const isShown = !maskValues || Boolean(revealed[rowKey]);
            return (
              <div key={rowKey} className="flex items-center gap-2">
                <input
                  value={row.key}
                  onChange={(e) => updateRow(idx, "key", e.target.value)}
                  placeholder={keyPlaceholder}
                  aria-label="Key name"
                  className="w-2/5 rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                />
                <div className="relative flex-1">
                  <input
                    type={isShown ? "text" : "password"}
                    value={row.value}
                    onChange={(e) => updateRow(idx, "value", e.target.value)}
                    placeholder={valuePlaceholder}
                    aria-label="Key value"
                    className={`w-full rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900 ${
                      maskValues ? "pr-9" : "pr-2.5"
                    }`}
                  />
                  {maskValues && (
                    <button
                      type="button"
                      onClick={() => setRevealed((p) => ({ ...p, [rowKey]: !p[rowKey] }))}
                      aria-label={isShown ? "Hide value" : "Show value"}
                      className="absolute top-1/2 right-1.5 flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                    >
                      {isShown ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                    </button>
                  )}
                </div>
                <button
                  type="button"
                  onClick={() => removeRow(idx)}
                  aria-label={`Remove row ${idx + 1}`}
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600"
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
