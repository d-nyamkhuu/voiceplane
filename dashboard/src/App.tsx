import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  BarChart3,
  Building2,
  ChevronRight,
  CornerDownLeft,
  FileText,
  Key,
  Layers,
  LogIn,
  LogOut,
  Menu,
  Mic,
  PanelLeftClose,
  PanelLeftOpen,
  Pause,
  Phone,
  Play,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Shield,
  Sparkles,
  Terminal,
  Webhook,
  X
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  setActiveNamespace,
  type AgentResponse,
  type AuthConfig,
  type AuthMeResponse,
  type ClusterOverview,
  type PodSummary,
  type ProjectRecord,
  type SecretSetSummary,
  type SessionRecord
} from "./api/client";
import { getRoleCapabilities } from "./auth/permissions";
import { PodLogDrawer, type LogTarget } from "./components/PodLogDrawer";
import { useToast } from "./components/Toast";
import { ConfirmDialog, Modal, type OrgOption } from "./components/ui";
import { Agents } from "./pages/Agents";
import { ApiKeys } from "./pages/ApiKeys";
import { AuditLogs } from "./pages/AuditLogs";
import { Login } from "./pages/Login";
import { Organizations } from "./pages/Organizations";
import { Overview } from "./pages/Overview";
import { Playground } from "./pages/Playground";
import { Secrets } from "./pages/Secrets";
import { Sessions } from "./pages/Sessions";
import { Sip } from "./pages/Sip";
import { Users } from "./pages/Users";
import { Webhooks } from "./pages/Webhooks";

interface NavItem {
  id: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

interface NavGroup {
  heading: string;
  items: NavItem[];
}

interface PaletteEntry {
  id: string;
  group: string;
  label: string;
  meta?: string;
  icon: React.ComponentType<{ className?: string }>;
  onSelect: () => void;
}

const VALID_TABS = new Set([
  "overview",
  "sessions",
  "audit",
  "agents",
  "playground",
  "secrets",
  "webhooks",
  "sip",
  "organizations",
  "apikeys",
  "users"
]);

function readRouteFromUrl(): { tab: string; org: string | null } {
  const seg = window.location.pathname.replace(/^\/+|\/+$/g, "").split("/")[0] || "overview";
  const tab = VALID_TABS.has(seg) ? seg : "overview";
  const params = new URLSearchParams(window.location.search);
  const org = params.get("org");
  return { tab, org };
}

function writeRouteToUrl(tab: string, org: string, replace = false) {
  const params = new URLSearchParams(window.location.search);
  if (org) params.set("org", org);
  const qs = params.toString();
  const nextUrl = `/${tab}${qs ? `?${qs}` : ""}`;
  if (window.location.pathname + window.location.search !== nextUrl) {
    if (replace) window.history.replaceState({ tab, org }, "", nextUrl);
    else window.history.pushState({ tab, org }, "", nextUrl);
  }
}

export default function App() {
  const toast = useToast();

  const [tab, setTabState] = useState(() => readRouteFromUrl().tab);
  const [openDeployFlag, setOpenDeployFlag] = useState(false);
  const [playgroundAgent, setPlaygroundAgent] = useState<string | null>(null);
  const [sessionsStatusFilter, setSessionsStatusFilter] = useState<string | null>(null);
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null);
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [showLogin, setShowLogin] = useState(false);

  const [overview, setOverview] = useState<ClusterOverview | null>(null);
  const [agents, setAgents] = useState<AgentResponse[]>([]);
  const [pods, setPods] = useState<PodSummary[]>([]);
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [secrets, setSecrets] = useState<SecretSetSummary[]>([]);
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [activeNs, setActiveNs] = useState<string>(() => {
    const urlOrg = readRouteFromUrl().org;
    if (urlOrg) {
      setActiveNamespace(urlOrg);
      return urlOrg;
    }
    return getActiveNamespace();
  });
  const refreshReqIdRef = useRef(0);
  const [initialLoading, setInitialLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [liveSyncPaused, setLiveSyncPaused] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [logTarget, setLogTarget] = useState<LogTarget | null>(null);

  const [playgroundCallActive, setPlaygroundCallActive] = useState(false);
  const [pendingNavAction, setPendingNavAction] = useState<{
    label: string;
    run: () => void;
  } | null>(null);

  const [cmdOpen, setCmdOpen] = useState(false);
  const [cmdQuery, setCmdQuery] = useState("");
  const [cmdIndex, setCmdIndex] = useState(0);
  const cmdInputRef = useRef<HTMLInputElement | null>(null);

  const [showChangePw, setShowChangePw] = useState(false);
  const [curPw, setCurPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [pwMsg, setPwMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const isMac = useMemo(
    () => typeof navigator !== "undefined" && /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent),
    []
  );

  const guardActiveCall = useCallback(
    (label: string, run: () => void) => {
      if (tab === "playground" && playgroundCallActive) {
        setPendingNavAction({ label, run });
        return;
      }
      run();
    },
    [tab, playgroundCallActive]
  );

  const navigateTab = useCallback(
    (nextTab: string, opts?: { openDeploy?: boolean; statusFilter?: string; agentName?: string }) => {
      const exec = () => {
        setTabState(nextTab);
        writeRouteToUrl(nextTab, getActiveNamespace());
        setMobileNavOpen(false);
        if (opts?.openDeploy) setOpenDeployFlag(true);
        if (opts?.statusFilter) setSessionsStatusFilter(opts.statusFilter);
        if (opts?.agentName) setPlaygroundAgent(opts.agentName);
      };
      if (nextTab !== tab) {
        guardActiveCall(`Leave Voice Playground`, exec);
      } else {
        exec();
      }
    },
    [tab, guardActiveCall]
  );

  const handleNamespaceChange = useCallback(
    (ns: string) => {
      if (ns === activeNs) return;
      guardActiveCall(`Switch organization to '${ns === "*" ? "All Organizations" : ns}'`, () => {
        setActiveNamespace(ns);
        setActiveNs(ns);
        writeRouteToUrl(tab, ns);
        setMobileNavOpen(false);
        toast.info(
          ns === "*" ? "Cluster-wide view enabled" : `Switched to ${ns}`,
          ns === "*"
            ? "Viewing all organizations in read-only mode."
            : "Dashboard scope updated to this organization."
        );
      });
    },
    [activeNs, tab, guardActiveCall, toast]
  );

  // Sync browser back/forward buttons
  useEffect(() => {
    writeRouteToUrl(tab, activeNs, true);
    const onPop = () => {
      const route = readRouteFromUrl();
      setTabState(route.tab);
      if (route.org && route.org !== getActiveNamespace()) {
        setActiveNamespace(route.org);
        setActiveNs(route.org);
      }
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const loadProjects = useCallback(async (me: AuthMeResponse | null) => {
    try {
      const list = await api.listProjects();
      setProjects(list);
      const defaultNs = me?.defaultNamespace || "pipecat-agents";
      const allowed = me?.user.allowedNamespaces || ["*"];
      const isSysAdmin = !me || me.user.role === "system_admin";
      const isAll = isSysAdmin || allowed.includes("*");
      const validNamespaces = new Set<string>([
        ...(isSysAdmin ? ["*"] : []),
        ...(isAll || allowed.includes(defaultNs) ? [defaultNs] : []),
        ...list.map((p) => p.namespace)
      ]);
      const current = getActiveNamespace();
      if (!validNamespaces.has(current) && validNamespaces.size > 0) {
        const first = isSysAdmin ? defaultNs : Array.from(validNamespaces)[0];
        setActiveNamespace(first);
        setActiveNs(first);
        writeRouteToUrl(readRouteFromUrl().tab, first, true);
      }
    } catch {
      // ignore if unauthenticated
    }
  }, []);

  const checkAuth = useCallback(async () => {
    try {
      const cfg = await api.getAuthConfig();
      setAuthConfig(cfg);
      try {
        const me = await api.getAuthMe();
        setAuthMe(me);
        const needsLogin = cfg.authRequired && !me.authenticated;
        setShowLogin(needsLogin);
        if (!needsLogin) {
          await loadProjects(me);
        }
      } catch {
        setAuthMe(null);
        setShowLogin(true);
      }
    } catch {
      // Gateway temporarily unreachable
    }
  }, [loadProjects]);

  const caps = getRoleCapabilities(authMe?.user.role);
  const { isSystemAdmin, canAdmin: isAdmin, canOperate } = caps;

  const refresh = useCallback(
    async (manual = false) => {
      if (showLogin) return;
      const reqId = ++refreshReqIdRef.current;
      if (manual) setSyncing(true);
      try {
        const [ov, ag, pd, se, sc] = await Promise.all([
          api.getOverview(),
          api.listAgents().catch(() => []),
          api.listPods().catch(() => []),
          api.listSessions().catch(() => []),
          canOperate ? api.listSecrets().catch(() => []) : Promise.resolve([])
        ]);
        if (reqId !== refreshReqIdRef.current) return;
        setOverview(ov);
        setAgents(ag);
        setPods(pd);
        setSessions(se);
        setSecrets(sc);
        setError(null);
        setLastSyncedAt(new Date());
      } catch (err) {
        if (reqId !== refreshReqIdRef.current) return;
        const raw = err instanceof Error ? err.message : String(err);
        if (raw.startsWith("401:")) {
          setShowLogin(true);
        } else {
          setError(formatApiError(err));
        }
      } finally {
        if (reqId === refreshReqIdRef.current) {
          setInitialLoading(false);
          if (manual) setSyncing(false);
        }
      }
    },
    [showLogin, canOperate]
  );

  useEffect(() => {
    void checkAuth();
  }, [checkAuth]);

  useEffect(() => {
    if (showLogin) return;
    void refresh();
    const timer = setInterval(() => {
      if (!liveSyncPaused && document.visibilityState === "visible") {
        void refresh();
      }
    }, 4000);
    return () => clearInterval(timer);
  }, [refresh, showLogin, activeNs, liveSyncPaused]);

  useEffect(() => {
    const handler = () => {
      void loadProjects(authMe);
    };
    window.addEventListener("pipecat:projects-changed", handler);
    return () => window.removeEventListener("pipecat:projects-changed", handler);
  }, [loadProjects, authMe]);

  // Global Cmd+K / Ctrl+K shortcut
  useEffect(() => {
    if (showLogin) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCmdQuery("");
        setCmdIndex(0);
        setCmdOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [showLogin]);

  async function handleLogout() {
    await api.logout();
    setCmdOpen(false);
    setAuthMe(null);
    setShowLogin(true);
  }

  async function handleChangePassword(e: React.FormEvent) {
    e.preventDefault();
    setPwMsg(null);
    try {
      await api.changePassword(curPw, newPw);
      setCurPw("");
      setNewPw("");
      setShowChangePw(false);
      toast.success("Password updated", "Your account password has been changed.");
    } catch (err) {
      setPwMsg(formatApiError(err));
    }
  }

  const navGroups: NavGroup[] = useMemo(
    () => [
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
          ...(isAdmin ? [{ id: "users", label: "Users & RBAC", icon: Shield }] : [])
        ]
      }
    ],
    [canOperate, isAdmin, isSystemAdmin]
  );

  const flatNavItems = useMemo(() => navGroups.flatMap((g) => g.items), [navGroups]);

  useEffect(() => {
    if (!authMe) return;
    if (!flatNavItems.some((item) => item.id === tab)) {
      setTabState("overview");
      writeRouteToUrl("overview", activeNs, true);
    }
  }, [authMe, flatNavItems, tab, activeNs]);

  const defaultNs = authMe?.defaultNamespace || "pipecat-agents";
  const allowedNs = authMe?.user.allowedNamespaces || ["*"];
  const canUseDefaultNs = isSystemAdmin || allowedNs.includes("*") || allowedNs.includes(defaultNs);
  const concreteOrgs: OrgOption[] = useMemo(
    () => [
      ...(canUseDefaultNs ? [{ label: `default · ${defaultNs}`, namespace: defaultNs }] : []),
      ...projects
        .filter((p) => p.namespace !== defaultNs)
        .map((p) => ({ label: `${p.name} · ${p.namespace}`, namespace: p.namespace }))
    ],
    [canUseDefaultNs, defaultNs, projects]
  );
  const orgOptions: OrgOption[] = useMemo(() => {
    const opts: OrgOption[] = [
      ...(isSystemAdmin ? [{ label: "All Organizations · Read-Only", namespace: "*" }] : []),
      ...concreteOrgs
    ];
    if (!opts.some((o) => o.namespace === activeNs)) {
      opts.unshift({ label: activeNs, namespace: activeNs });
    }
    return opts;
  }, [isSystemAdmin, concreteOrgs, activeNs]);

  // Spotlight Command Palette items (Actions + Agents + Pods + Pages + Orgs)
  const paletteEntries = useMemo<PaletteEntry[]>(() => {
    const q = cmdQuery.trim().toLowerCase();
    const list: PaletteEntry[] = [];

    if (canOperate && activeNs !== "*") {
      list.push({
        id: "act-deploy",
        group: "Quick Actions",
        label: "Deploy New Agent",
        meta: activeNs,
        icon: Plus,
        onSelect: () => navigateTab("agents", { openDeploy: true })
      });
    }
    list.push({
      id: "act-refresh",
      group: "Quick Actions",
      label: "Refresh Cluster Data",
      meta: "Sync now",
      icon: RefreshCw,
      onSelect: () => {
        void refresh(true);
        toast.info("Refreshing cluster data");
      }
    });

    for (const item of flatNavItems) {
      list.push({
        id: `page-${item.id}`,
        group: "Pages",
        label: item.label,
        icon: item.icon,
        onSelect: () => navigateTab(item.id)
      });
    }

    for (const a of agents) {
      list.push({
        id: `agent-${a.namespace}/${a.name}`,
        group: "Agents",
        label: a.name,
        meta: `${a.counts.warm} warm · ${a.spec.transports.default}`,
        icon: Layers,
        onSelect: () =>
          canOperate ? navigateTab("playground", { agentName: a.name }) : navigateTab("agents")
      });
    }

    for (const p of pods.slice(0, 12)) {
      list.push({
        id: `pod-${p.namespace}/${p.name}`,
        group: "Pod Logs",
        label: p.name,
        meta: p.state,
        icon: Terminal,
        onSelect: () => setLogTarget({ name: p.name, namespace: p.namespace })
      });
    }

    for (const o of orgOptions) {
      list.push({
        id: `org-${o.namespace}`,
        group: "Switch Organization",
        label: o.label,
        meta: o.namespace,
        icon: Building2,
        onSelect: () => handleNamespaceChange(o.namespace)
      });
    }

    if (!q) return list;
    return list.filter(
      (e) =>
        e.label.toLowerCase().includes(q) ||
        (e.meta && e.meta.toLowerCase().includes(q)) ||
        e.group.toLowerCase().includes(q)
    );
  }, [
    cmdQuery,
    canOperate,
    activeNs,
    flatNavItems,
    agents,
    pods,
    orgOptions,
    navigateTab,
    refresh,
    toast,
    handleNamespaceChange
  ]);

  useEffect(() => {
    setCmdIndex(0);
  }, [cmdQuery, cmdOpen]);

  const groupedPalette = useMemo(() => {
    const groups: Array<{ heading: string; items: Array<PaletteEntry & { flatIdx: number }> }> = [];
    const map = new Map<string, Array<PaletteEntry & { flatIdx: number }>>();
    paletteEntries.forEach((entry, flatIdx) => {
      let arr = map.get(entry.group);
      if (!arr) {
        arr = [];
        map.set(entry.group, arr);
        groups.push({ heading: entry.group, items: arr });
      }
      arr.push({ ...entry, flatIdx });
    });
    return groups;
  }, [paletteEntries]);

  function handlePaletteKeyDown(e: React.KeyboardEvent) {
    if (paletteEntries.length === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setCmdIndex((i) => (i + 1) % paletteEntries.length);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setCmdIndex((i) => (i - 1 + paletteEntries.length) % paletteEntries.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const chosen = paletteEntries[cmdIndex];
      if (chosen) {
        setCmdOpen(false);
        chosen.onSelect();
      }
    }
  }

  if (showLogin) {
    return (
      <Login
        config={authConfig}
        onSuccess={async () => {
          setShowLogin(false);
          await checkAuth();
        }}
        onCancel={!authConfig?.authRequired ? () => setShowLogin(false) : undefined}
      />
    );
  }

  const activeNavMeta = flatNavItems.find((i) => i.id === tab);
  const activeOrgMeta = orgOptions.find((o) => o.namespace === activeNs);

  const renderSidebarContent = (collapsed: boolean, isMobile = false) => (
    <>
      <div className="flex items-center justify-between gap-2 px-1">
        <div className="flex min-w-0 items-center gap-2">
          <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-indigo-600 shadow-2xs">
            <Radio className="h-4 w-4 text-white" />
          </div>
          {!collapsed && (
            <span className="truncate text-base font-bold tracking-tight text-slate-900">
              pipecat-k8s
            </span>
          )}
        </div>
        {isMobile ? (
          <button
            type="button"
            onClick={() => setMobileNavOpen(false)}
            aria-label="Close navigation"
            className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-500 hover:bg-slate-200/70 hover:text-slate-900"
          >
            <X className="h-4 w-4" />
          </button>
        ) : (
          <button
            type="button"
            onClick={() => setSidebarCollapsed((c) => !c)}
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
              onChange={(e) => handleNamespaceChange(e.target.value)}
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
        onClick={() => {
          setCmdQuery("");
          setCmdIndex(0);
          setCmdOpen(true);
        }}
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
                    onClick={() => navigateTab(item.id)}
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
                  <button
                    type="button"
                    onClick={() => {
                      setPwMsg(null);
                      setShowChangePw(true);
                    }}
                    className="inline-flex min-h-[26px] items-center rounded px-1.5 text-[11px] font-medium text-slate-500 hover:bg-slate-100 hover:text-indigo-600"
                    title="Change password"
                  >
                    Password
                  </button>
                  <button
                    type="button"
                    onClick={() => void handleLogout()}
                    className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-medium text-slate-500 hover:bg-rose-50 hover:text-rose-600"
                  >
                    <LogOut className="h-3 w-3" /> Out
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  onClick={() => setShowLogin(true)}
                  className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-semibold text-indigo-600 hover:bg-indigo-50"
                >
                  <LogIn className="h-3 w-3" /> Sign in
                </button>
              )}
            </div>
          </div>
        )}
        {!collapsed && (
          <div className="flex items-center justify-between px-1 text-xs text-slate-500">
            {isSystemAdmin ? (
              <a
                href="/metrics"
                target="_blank"
                rel="noreferrer"
                className="inline-flex min-h-[26px] items-center text-[11px] hover:text-indigo-600"
              >
                Prometheus /metrics ↗
              </a>
            ) : (
              <span className="text-[11px] text-slate-400">
                {caps.isViewer ? "Read-only mode" : "Tenant workspace"}
              </span>
            )}
          </div>
        )}
      </div>
    </>
  );

  return (
    <div className="flex min-h-screen bg-slate-50 text-slate-900">
      {/* Desktop Sidebar (Hidden below lg, collapsible on lg+) */}
      <aside
        className={`hidden shrink-0 flex-col border-r border-slate-200 bg-slate-100 px-3 py-4 transition-[width] duration-200 lg:flex ${
          sidebarCollapsed ? "w-[68px]" : "w-60"
        }`}
      >
        {renderSidebarContent(sidebarCollapsed, false)}
      </aside>

      {/* Mobile / Tablet Slide-Over Sidebar (< lg) */}
      {mobileNavOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden">
          <div
            className="fixed inset-0 bg-slate-900/30 backdrop-blur-[1px]"
            onClick={() => setMobileNavOpen(false)}
            aria-hidden="true"
          />
          <aside className="relative z-10 flex h-full w-64 flex-col border-r border-slate-200 bg-slate-100 px-3.5 py-4 shadow-2xl">
            {renderSidebarContent(false, true)}
          </aside>
        </div>
      )}

      {/* Right Column: Top Utility Bar + Main Content Canvas */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-12 shrink-0 items-center justify-between gap-3 border-b border-slate-200 bg-white/90 px-4 backdrop-blur-xs lg:px-8">
          <div className="flex min-w-0 items-center gap-2.5">
            <button
              type="button"
              onClick={() => setMobileNavOpen(true)}
              aria-label="Open navigation menu"
              className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 lg:hidden"
            >
              <Menu className="h-4 w-4" />
            </button>
            <div className="flex min-w-0 items-center gap-1.5 text-xs text-slate-500">
              <span className="inline-flex items-center gap-1.5 truncate font-medium text-slate-700">
                <span
                  className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                    activeNs === "*" ? "bg-amber-500" : "bg-emerald-500"
                  }`}
                />
                <span className="truncate">{activeOrgMeta?.label || activeNs}</span>
              </span>
              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-300" />
              <span className="truncate font-semibold text-slate-900">
                {activeNavMeta?.label || "Overview"}
              </span>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-2">
            {playgroundCallActive && (
              <span className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border border-emerald-200 bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-700">
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500" />
                Live Call Active
              </span>
            )}
            <button
              type="button"
              onClick={() => setLiveSyncPaused((p) => !p)}
              title={
                liveSyncPaused
                  ? "Resume 4s live polling"
                  : `Live polling every 4s${lastSyncedAt ? ` (last: ${lastSyncedAt.toLocaleTimeString()})` : ""} — click to pause`
              }
              className={`inline-flex h-7 items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 text-xs font-medium transition ${
                liveSyncPaused
                  ? "border-slate-200 bg-slate-100 text-slate-600 hover:bg-slate-200/70"
                  : "border-emerald-200 bg-emerald-50/70 text-emerald-700 hover:bg-emerald-50"
              }`}
            >
              {liveSyncPaused ? (
                <Pause className="h-3 w-3" />
              ) : (
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-emerald-500" />
              )}
              {liveSyncPaused ? "Paused" : "Live"}
            </button>
            <button
              type="button"
              onClick={() => void refresh(true)}
              disabled={syncing}
              aria-label="Refresh cluster data"
              title="Refresh now"
              className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 transition hover:bg-slate-50 hover:text-indigo-600 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${syncing ? "animate-spin" : ""}`} />
            </button>
          </div>
        </header>

        <main className="flex-1 overflow-y-auto px-4 py-6 sm:px-6 lg:px-10 lg:py-7">
          <div className="mx-auto max-w-6xl space-y-5">
            {error && (
              <div className="flex items-center justify-between gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs text-amber-900">
                <span>Gateway notice: {error}</span>
                <button
                  type="button"
                  onClick={() => void refresh(true)}
                  className="shrink-0 font-semibold text-amber-800 underline hover:text-amber-950"
                >
                  Retry
                </button>
              </div>
            )}

            <div key={activeNs}>
              {tab === "overview" && (
                <Overview
                  overview={overview}
                  agents={agents}
                  pods={pods}
                  sessions={sessions}
                  secrets={secrets}
                  organizations={concreteOrgs}
                  canOperate={canOperate}
                  initialLoading={initialLoading}
                  onSwitchOrg={handleNamespaceChange}
                  onNavigate={navigateTab}
                  onOpenPlayground={(agentName) => navigateTab("playground", { agentName })}
                  onInspectPodLogs={(name, namespace) => setLogTarget({ name, namespace })}
                />
              )}
              {tab === "agents" && (
                <Agents
                  agents={agents}
                  pods={pods}
                  secrets={secrets}
                  organizations={concreteOrgs}
                  canOperate={canOperate}
                  initialLoading={initialLoading}
                  defaultRunnerImage={
                    overview?.defaultRunnerImage || "pipecat-k8s/runner-base:dev"
                  }
                  initialOpenDeploy={openDeployFlag}
                  onConsumeOpenDeploy={() => setOpenDeployFlag(false)}
                  onSwitchOrg={handleNamespaceChange}
                  onNavigate={navigateTab}
                  onOpenPlayground={(agentName) => navigateTab("playground", { agentName })}
                  onInspectPodLogs={(name, namespace) => setLogTarget({ name, namespace })}
                  onRefresh={() => void refresh()}
                />
              )}
              {tab === "sessions" && (
                <Sessions
                  sessions={sessions}
                  canOperate={canOperate}
                  initialLoading={initialLoading}
                  initialStatusFilter={sessionsStatusFilter}
                  onConsumeStatusFilter={() => setSessionsStatusFilter(null)}
                  onInspectPodLogs={(name, namespace) => setLogTarget({ name, namespace })}
                  onRefresh={() => void refresh()}
                />
              )}
              {tab === "secrets" && canOperate && (
                <Secrets
                  secrets={secrets}
                  agents={agents}
                  organizations={concreteOrgs}
                  canOperate={canOperate}
                  onSwitchOrg={handleNamespaceChange}
                  onRefresh={() => void refresh()}
                />
              )}
              {tab === "webhooks" && (
                <Webhooks
                  isSystemAdmin={isSystemAdmin}
                  canOperate={canOperate}
                  organizations={concreteOrgs}
                  onSwitchOrg={handleNamespaceChange}
                />
              )}
              {tab === "sip" && canOperate && (
                <Sip agents={agents} isSystemAdmin={isSystemAdmin} />
              )}
              {tab === "organizations" && (
                <Organizations
                  isSystemAdmin={isSystemAdmin}
                  defaultNamespace={defaultNs}
                  agents={agents}
                  pods={pods}
                  onSwitchOrg={handleNamespaceChange}
                />
              )}
              {tab === "apikeys" && <ApiKeys organizations={concreteOrgs} caps={caps} />}
              {tab === "users" && isAdmin && (
                <Users
                  organizations={concreteOrgs}
                  caps={caps}
                  currentUserEmail={authMe?.user.email}
                />
              )}
              {tab === "audit" && isSystemAdmin && <AuditLogs />}
              {tab === "playground" && canOperate && (
                <Playground
                  agents={agents}
                  organizations={concreteOrgs}
                  initialAgent={playgroundAgent}
                  onConsumeInitialAgent={() => setPlaygroundAgent(null)}
                  onActiveCallChange={setPlaygroundCallActive}
                  onSwitchOrg={handleNamespaceChange}
                  onNavigate={navigateTab}
                  onInspectPodLogs={(name, namespace) => setLogTarget({ name, namespace })}
                  onRefresh={() => void refresh()}
                />
              )}
            </div>
          </div>
        </main>
      </div>

      {/* Shared Interactive Pod Logs Drawer */}
      <PodLogDrawer target={logTarget} onClose={() => setLogTarget(null)} />

      {/* Spotlight Cmd+K / Ctrl+K Command Palette */}
      <Modal
        open={cmdOpen}
        title="Command Palette"
        onClose={() => setCmdOpen(false)}
        maxWidth="max-w-lg"
        hideHeader
      >
        <div className="flex flex-col">
          <div className="flex items-center gap-2.5 border-b border-slate-200 px-4 py-3">
            <Search className="h-4 w-4 shrink-0 text-slate-400" />
            <input
              ref={cmdInputRef}
              autoFocus
              value={cmdQuery}
              onChange={(e) => setCmdQuery(e.target.value)}
              onKeyDown={handlePaletteKeyDown}
              placeholder="Jump to a page, agent, pod log, action, or org..."
              className="w-full bg-transparent text-sm text-slate-900 placeholder:text-slate-400 focus:outline-none"
            />
            <kbd className="shrink-0 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] text-slate-500">
              ESC
            </kbd>
          </div>

          <div className="max-h-[380px] overflow-y-auto p-2">
            {groupedPalette.length === 0 ? (
              <div className="px-4 py-8 text-center text-xs text-slate-500">
                No matching pages, agents, pods, or organizations.
              </div>
            ) : (
              groupedPalette.map((grp) => (
                <div key={grp.heading} className="mb-2 last:mb-0">
                  <div className="px-2.5 py-1 text-[11px] font-semibold tracking-wider text-slate-400 uppercase">
                    {grp.heading}
                  </div>
                  <div className="space-y-0.5">
                    {grp.items.map((entry) => {
                      const Icon = entry.icon;
                      const isSelected = entry.flatIdx === cmdIndex;
                      return (
                        <button
                          key={entry.id}
                          type="button"
                          onMouseEnter={() => setCmdIndex(entry.flatIdx)}
                          onClick={() => {
                            setCmdOpen(false);
                            entry.onSelect();
                          }}
                          className={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition ${
                            isSelected
                              ? "bg-indigo-50 font-semibold text-indigo-700"
                              : "font-medium text-slate-700 hover:bg-slate-100"
                          }`}
                        >
                          <span className="flex min-w-0 items-center gap-2.5">
                            <Icon
                              className={`h-4 w-4 shrink-0 ${
                                isSelected ? "text-indigo-600" : "text-slate-400"
                              }`}
                            />
                            <span className="truncate">{entry.label}</span>
                          </span>
                          {entry.meta && (
                            <span className="shrink-0 font-mono text-[11px] text-slate-400">
                              {entry.meta}
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                </div>
              ))
            )}
          </div>

          <div className="flex items-center justify-between border-t border-slate-200 bg-slate-50/80 px-4 py-2 text-[11px] text-slate-500">
            <span className="inline-flex items-center gap-3">
              <span>↑↓ Navigate</span>
              <span className="inline-flex items-center gap-1">
                <CornerDownLeft className="h-3 w-3" /> Select
              </span>
            </span>
            <span>{paletteEntries.length} results</span>
          </div>
        </div>
      </Modal>

      {/* Active Call Navigation Guard */}
      <ConfirmDialog
        open={Boolean(pendingNavAction)}
        title="Disconnect active voice call?"
        description="You currently have a live Voice Playground session running. Leaving this page will hang up the call and release its claimed pod."
        confirmLabel={pendingNavAction?.label || "Hang Up & Leave"}
        onConfirm={() => {
          const action = pendingNavAction;
          setPendingNavAction(null);
          setPlaygroundCallActive(false);
          action?.run();
        }}
        onCancel={() => setPendingNavAction(null)}
      />

      {/* Change Password Modal */}
      <Modal
        open={showChangePw}
        title="Change Password"
        onClose={() => setShowChangePw(false)}
        maxWidth="max-w-sm"
        footer={
          <>
            <button
              type="button"
              onClick={() => setShowChangePw(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="change-pw-form"
              className="rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
            >
              Update Password
            </button>
          </>
        }
      >
        <form id="change-pw-form" onSubmit={handleChangePassword} className="space-y-3.5">
          {pwMsg && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-2.5 text-xs text-rose-700">
              {pwMsg}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-medium text-slate-700">Current password</span>
            <input
              type="password"
              value={curPw}
              onChange={(e) => setCurPw(e.target.value)}
              required
              className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-medium text-slate-700">New password (min 12 chars)</span>
            <input
              type="password"
              minLength={12}
              value={newPw}
              onChange={(e) => setNewPw(e.target.value)}
              required
              className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
        </form>
      </Modal>
    </div>
  );
}
