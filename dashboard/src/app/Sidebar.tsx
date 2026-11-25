import React, { useMemo } from "react";
import {
  BarChart3,
  Building2,
  Check,
  Copy,
  FileText,
  Key,
  Layers,
  LogIn,
  LogOut,
  Mic,
  PanelLeftClose,
  PanelLeftOpen,
  Phone,
  Play,
  Radio,
  Search,
  Shield,
  Sparkles,
  Webhook,
  X
} from "lucide-react";
import type { AuthMeResponse } from "../api/client";
import type { RoleCapabilities } from "../auth/permissions";
import type { OrgOption } from "../components/ui";
import { useCopyFeedback } from "../hooks/useCopyFeedback";

export interface NavItem {
  id: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

export interface NavGroup {
  heading: string;
  items: NavItem[];
}

export function buildNavGroups({
  isSystemAdmin,
  canOperate,
  canAdmin
}: Pick<RoleCapabilities, "isSystemAdmin" | "canOperate" | "canAdmin">): NavGroup[] {
  return [
    {
      heading: "OBSERVABILITY",
      items: [
        { id: "overview", label: "Overview", icon: BarChart3 },
        { id: "sessions", label: "Sessions", icon: Play },
        ...(isSystemAdmin ? [{ id: "audit", label: "Audit Logs", icon: FileText }] : [])
      ]
    },
    {
      heading: "WORKLOADS",
      items: [
        { id: "agents", label: "Agents & Pools", icon: Layers },
        ...(canOperate ? [{ id: "playground", label: "Voice Playground", icon: Mic }] : [])
      ]
    },
    {
      heading: "INTEGRATIONS",
      items: [
        ...(canOperate ? [{ id: "secrets", label: "AI Providers & Secrets", icon: Sparkles }] : []),
        { id: "webhooks", label: "Webhooks", icon: Webhook },
        ...(canOperate ? [{ id: "sip", label: "SIP & Telephony", icon: Phone }] : [])
      ]
    },
    {
      heading: "ACCESS & TENANTS",
      items: [
        { id: "organizations", label: "Organizations", icon: Building2 },
        { id: "apikeys", label: "API Keys", icon: Key },
        ...(canAdmin ? [{ id: "users", label: "Users & RBAC", icon: Shield }] : [])
      ]
    }
  ];
}

export function SidebarContent({
  collapsed,
  isMobile = false,
  navGroups,
  tab,
  activeNs,
  orgOptions,
  authMe,
  caps,
  onNavigate,
  onSwitchOrg,
  onOpenPalette,
  onToggleCollapsed,
  onCloseMobile,
  onChangePassword,
  onLogout,
  onSignIn
}: {
  collapsed: boolean;
  isMobile?: boolean;
  navGroups: NavGroup[];
  tab: string;
  activeNs: string;
  orgOptions: OrgOption[];
  authMe: AuthMeResponse | null;
  caps: RoleCapabilities;
  onNavigate: (tab: string) => void;
  onSwitchOrg: (ns: string) => void;
  onOpenPalette: () => void;
  onToggleCollapsed: () => void;
  onCloseMobile: () => void;
  onChangePassword: () => void;
  onLogout: () => void;
  onSignIn: () => void;
}) {
  const isMac = useMemo(
    () => typeof navigator !== "undefined" && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent),
    []
  );
  const { copied: copiedMetricsCmd, copy: copyMetricsCmd } = useCopyFeedback();
  const authUser = authMe?.user;
  const showPasswordButton =
    Boolean(authMe?.authenticated) &&
    !(authUser?.authProvider && authUser.authProvider !== "local") &&
    !["oauth2", "saml", "scim"].includes(authUser?.authType || "");

  return (
    <>
      <div className="flex items-center justify-between gap-2 px-1">
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-indigo-600 shadow-2xs">
            <Radio className="h-4 w-4 text-white" />
          </div>
          {!collapsed && (
            <span className="truncate text-base font-bold tracking-tight text-slate-900">
              Voiceplane
            </span>
          )}
        </div>
        {isMobile ? (
          <button
            type="button"
            onClick={onCloseMobile}
            aria-label="Close navigation"
            className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-500 hover:bg-slate-200/70 hover:text-slate-900"
          >
            <X className="h-4 w-4" />
          </button>
        ) : (
          <button
            type="button"
            onClick={onToggleCollapsed}
            aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
            title={collapsed ? "Expand sidebar" : "Collapse sidebar"}
            className="hidden h-7 w-7 shrink-0 items-center justify-center rounded-lg text-slate-400 transition hover:bg-slate-200/70 hover:text-slate-700 lg:flex"
          >
            {collapsed ? (
              <PanelLeftOpen className="h-4 w-4" />
            ) : (
              <PanelLeftClose className="h-4 w-4" />
            )}
          </button>
        )}
      </div>

      {/* Organization Switcher */}
      {!collapsed && (
        <div className="mt-4">
          <div className="relative flex items-center rounded-xl border border-slate-200 bg-white px-2.5 py-2 shadow-2xs">
            <span
              className={`mr-2 h-2 w-2 shrink-0 rounded-full ${
                activeNs === "*" ? "bg-amber-500" : "bg-emerald-500"
              }`}
            />
            <select
              value={activeNs}
              onChange={(e) => onSwitchOrg(e.target.value)}
              aria-label="Select Organization"
              className="w-full cursor-pointer truncate bg-transparent text-xs font-medium text-slate-800"
            >
              {orgOptions.map((opt) => (
                <option key={opt.namespace} value={opt.namespace}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>
      )}

      {/* Cmd+K Search Trigger */}
      <button
        type="button"
        onClick={onOpenPalette}
        title="Quick Search"
        aria-label="Open command palette"
        className={`mt-2.5 flex items-center rounded-lg border border-slate-200 bg-white text-xs text-slate-500 shadow-2xs transition hover:border-slate-300 hover:text-slate-700 ${
          collapsed ? "h-9 w-full justify-center px-0" : "justify-between px-2.5 py-1.5"
        }`}
      >
        <span className="inline-flex items-center gap-1.5">
          <Search className="h-3.5 w-3.5" />
          {!collapsed && "Search..."}
        </span>
        {!collapsed && (
          <kbd className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] text-slate-500">
            {isMac ? "⌘ K" : "Ctrl K"}
          </kbd>
        )}
      </button>

      {/* Grouped Navigation */}
      <nav aria-label="Primary navigation" className="mt-5 flex-1 space-y-5 overflow-y-auto">
        {navGroups.map((group) => (
          <div key={group.heading}>
            {!collapsed && (
              <div className="mb-1.5 px-2 text-[11px] font-semibold tracking-wider text-slate-400 uppercase">
                {group.heading}
              </div>
            )}
            <div className="space-y-1">
              {group.items.map((item) => {
                const Icon = item.icon;
                const active = tab === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => onNavigate(item.id)}
                    aria-current={active ? "page" : undefined}
                    title={collapsed ? item.label : undefined}
                    className={`relative flex w-full items-center rounded-lg text-xs transition ${
                      collapsed ? "justify-center px-2 py-2.5" : "gap-2.5 px-2.5 py-2"
                    } ${
                      active
                        ? "bg-white font-semibold text-indigo-700 shadow-2xs ring-1 ring-slate-200/90"
                        : "font-medium text-slate-600 hover:bg-slate-200/60 hover:text-slate-900"
                    }`}
                  >
                    {active && !collapsed && (
                      <span
                        aria-hidden="true"
                        className="absolute top-1.5 bottom-1.5 left-0 w-[3px] rounded-r-full bg-indigo-600"
                      />
                    )}
                    <Icon
                      className={`h-4 w-4 shrink-0 ${
                        active ? "text-indigo-600" : "text-slate-400"
                      }`}
                    />
                    {!collapsed && <span className="truncate">{item.label}</span>}
                  </button>
                );
              })}
            </div>
          </div>
        ))}
      </nav>

      {/* Footer Profile & Metrics */}
      <div className="mt-4 space-y-2.5 border-t border-slate-200 pt-3">
        {authMe && !collapsed && (
          <div className="rounded-xl border border-slate-200 bg-white p-2.5 text-xs shadow-2xs">
            <div className="truncate font-semibold text-slate-900">{authMe.user.name}</div>
            <div className="truncate font-mono text-[11px] text-slate-500">
              {authMe.user.email}
            </div>
            <div className="mt-2 flex items-center justify-between gap-1">
              <span className="whitespace-nowrap rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700 uppercase">
                {authMe.user.role === "system_admin" ? "SYS ADMIN" : authMe.user.role}
              </span>
              {authMe.authenticated ? (
                <div className="flex items-center gap-1">
                  {showPasswordButton && (
                    <button
                      type="button"
                      onClick={onChangePassword}
                      className="inline-flex min-h-[26px] items-center rounded px-1.5 text-[11px] font-medium text-slate-500 hover:bg-slate-100 hover:text-indigo-600"
                      title="Change password"
                    >
                      Password
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={onLogout}
                    aria-label="Sign out"
                    className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-medium text-slate-500 hover:bg-rose-50 hover:text-rose-600"
                  >
                    <LogOut className="h-3 w-3" /> Out
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={onSignIn}
                  className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-semibold text-indigo-600 hover:bg-indigo-50"
                >
                  <LogIn className="h-3 w-3" /> Sign in
                </button>
              )}
            </div>
          </div>
        )}
        {!collapsed && (
          <div className="flex items-center justify-between gap-1 px-1 text-xs text-slate-500">
            {caps.isSystemAdmin ? (
              <button
                type="button"
                onClick={() =>
                  void copyMetricsCmd("kubectl port-forward svc/voiceplane-gateway-metrics 9090")
                }
                title="Copy: kubectl port-forward svc/voiceplane-gateway-metrics 9090 (Prometheus :9090/metrics is cluster-internal)"
                className="inline-flex min-h-[26px] min-w-0 items-center gap-1 truncate text-left font-mono text-[10px] text-slate-500 hover:text-indigo-600"
              >
                {copiedMetricsCmd ? (
                  <Check className="h-3 w-3 shrink-0 text-emerald-600" />
                ) : (
                  <Copy className="h-3 w-3 shrink-0" />
                )}
                <span className="truncate">
                  {copiedMetricsCmd ? "Copied :9090 port-forward" : "port-forward :9090/metrics"}
                </span>
              </button>
            ) : (
              <span className="text-[11px] text-slate-400">
                {caps.isViewer ? "Read-only mode" : "Tenant workspace"}
              </span>
            )}
            <a
              href="/healthz"
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-h-[26px] shrink-0 items-center text-[10px] text-slate-400 hover:text-indigo-600"
              title="Gateway health status"
            >
              /healthz
            </a>
          </div>
        )}
      </div>
    </>
  );
}
