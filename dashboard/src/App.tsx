import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  BarChart3,
  Building2,
  FileText,
  Key,
  Layers,
  LogIn,
  LogOut,
  Mic,
  Phone,
  Play,
  Radio,
  RefreshCw,
  Search,
  Shield,
  Sparkles,
  Webhook
} from "lucide-react";
import {
  api,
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
import { Modal, type OrgOption } from "./components/ui";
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

export default function App() {
  const [tab, setTab] = useState("overview");
  const [openDeployFlag, setOpenDeployFlag] = useState(false);
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null);
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [showLogin, setShowLogin] = useState(false);

  const [overview, setOverview] = useState<ClusterOverview | null>(null);
  const [agents, setAgents] = useState<AgentResponse[]>([]);
  const [pods, setPods] = useState<PodSummary[]>([]);
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [secrets, setSecrets] = useState<SecretSetSummary[]>([]);
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [activeNs, setActiveNs] = useState<string>(getActiveNamespace());

  const [cmdOpen, setCmdOpen] = useState(false);
  const [cmdQuery, setCmdQuery] = useState("");
  const [showChangePw, setShowChangePw] = useState(false);
  const [curPw, setCurPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [pwMsg, setPwMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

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

  const refresh = useCallback(async () => {
    if (showLogin) return;
    try {
      const [ov, ag, pd, se, sc] = await Promise.all([
        api.getOverview(),
        api.listAgents().catch(() => []),
        api.listPods().catch(() => []),
        api.listSessions().catch(() => []),
        canOperate ? api.listSecrets().catch(() => []) : Promise.resolve([])
      ]);
      setOverview(ov);
      setAgents(ag);
      setPods(pd);
      setSessions(se);
      setSecrets(sc);
      setError(null);
    } catch (err) {
      const msg = String(err);
      if (msg.startsWith("401:")) {
        setShowLogin(true);
      } else {
        setError(msg);
      }
    }
  }, [showLogin, canOperate]);

  useEffect(() => {
    checkAuth();
  }, [checkAuth]);

  useEffect(() => {
    if (showLogin) return;
    refresh();
    const timer = setInterval(refresh, 4000);
    return () => clearInterval(timer);
  }, [refresh, showLogin, activeNs]);

  useEffect(() => {
    const handler = () => {
      loadProjects(authMe);
    };
    window.addEventListener("pipecat:projects-changed", handler);
    return () => window.removeEventListener("pipecat:projects-changed", handler);
  }, [loadProjects, authMe]);

  // Global Cmd+K / Ctrl+K shortcut
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCmdQuery("");
        setCmdOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  function handleNamespaceChange(ns: string) {
    setActiveNamespace(ns);
    setActiveNs(ns);
  }

  function handleNavigate(nextTab: string, opts?: { openDeploy?: boolean }) {
    setTab(nextTab);
    if (opts?.openDeploy) setOpenDeployFlag(true);
  }

  async function handleLogout() {
    await api.logout();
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
      setPwMsg("Password updated successfully.");
      setTimeout(() => {
        setShowChangePw(false);
        setPwMsg(null);
      }, 1000);
    } catch (err) {
      setPwMsg(String(err));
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

  // If role changes (e.g. re-login as lower role) and active tab is no longer permitted, return to overview
  useEffect(() => {
    if (!flatNavItems.some((item) => item.id === tab)) {
      setTab("overview");
    }
  }, [flatNavItems, tab]);

  if (showLogin) {
    return (
      <Login
        config={authConfig}
        onSuccess={async () => {
          setShowLogin(false);
          await checkAuth();
          await refresh();
        }}
        onCancel={!authConfig?.authRequired ? () => setShowLogin(false) : undefined}
      />
    );
  }

  const defaultNs = authMe?.defaultNamespace || "pipecat-agents";
  const allowedNs = authMe?.user.allowedNamespaces || ["*"];
  const canUseDefaultNs = isSystemAdmin || allowedNs.includes("*") || allowedNs.includes(defaultNs);
  const concreteOrgs: OrgOption[] = [
    ...(canUseDefaultNs ? [{ label: `default · ${defaultNs}`, namespace: defaultNs }] : []),
    ...projects
      .filter((p) => p.namespace !== defaultNs)
      .map((p) => ({ label: `${p.name} · ${p.namespace}`, namespace: p.namespace }))
  ];
  const orgOptions: OrgOption[] = [
    ...(isSystemAdmin ? [{ label: "All Organizations · Read-Only", namespace: "*" }] : []),
    ...concreteOrgs
  ];
  if (!orgOptions.some((o) => o.namespace === activeNs)) {
    orgOptions.unshift({ label: activeNs, namespace: activeNs });
  }

  const cmdMatches = flatNavItems.filter((item) =>
    item.label.toLowerCase().includes(cmdQuery.trim().toLowerCase())
  );
  const orgMatches = orgOptions.filter((o) =>
    o.label.toLowerCase().includes(cmdQuery.trim().toLowerCase())
  );

  return (
    <div className="flex min-h-screen bg-slate-50 text-slate-900">
      {/* Polar Enterprise 240px Light Neutral Sidebar (#F1F5F9) */}
      <aside className="flex w-60 shrink-0 flex-col border-r border-slate-200 bg-slate-100 px-3.5 py-4">
        <div className="flex items-center gap-2 px-1.5">
          <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-indigo-600 shadow-2xs">
            <Radio className="h-4 w-4 text-white" />
          </div>
          <span className="text-base font-bold tracking-tight text-slate-900">pipecat-k8s</span>
        </div>

        {/* Organization Switcher */}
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
              className="w-full cursor-pointer truncate bg-transparent text-xs font-medium text-slate-800 focus:outline-none"
            >
              {orgOptions.map((opt) => (
                <option key={opt.namespace} value={opt.namespace}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Cmd+K Search Trigger */}
        <button
          type="button"
          onClick={() => {
            setCmdQuery("");
            setCmdOpen(true);
          }}
          className="mt-2.5 flex items-center justify-between rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs text-slate-400 shadow-2xs transition hover:border-slate-300 hover:text-slate-600"
        >
          <span className="inline-flex items-center gap-1.5">
            <Search className="h-3.5 w-3.5" /> Search...
          </span>
          <kbd className="rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[10px] text-slate-500">
            ⌘ K
          </kbd>
        </button>

        {/* Grouped Navigation */}
        <nav className="mt-5 flex-1 space-y-5 overflow-y-auto">
          {navGroups.map((group) => (
            <div key={group.heading}>
              <div className="mb-1.5 px-2 text-[10px] font-semibold tracking-wider text-slate-400 uppercase">
                {group.heading}
              </div>
              <div className="space-y-0.5">
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const active = tab === item.id;
                  return (
                    <button
                      key={item.id}
                      onClick={() => setTab(item.id)}
                      className={`flex w-full items-center gap-2.5 rounded-lg px-2.5 py-2 text-xs transition ${
                        active
                          ? "bg-indigo-50 font-semibold text-indigo-700"
                          : "font-medium text-slate-600 hover:bg-slate-200/60 hover:text-slate-900"
                      }`}
                    >
                      <Icon
                        className={`h-4 w-4 shrink-0 ${
                          active ? "text-indigo-600" : "text-slate-400"
                        }`}
                      />
                      <span className="truncate">{item.label}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>

        {/* Footer Profile & Metrics */}
        <div className="mt-4 space-y-2.5 border-t border-slate-200 pt-3">
          {authMe && (
            <div className="rounded-xl border border-slate-200 bg-white p-2.5 text-[11px] shadow-2xs">
              <div className="truncate font-semibold text-slate-900">{authMe.user.name}</div>
              <div className="truncate font-mono text-[10px] text-slate-500">
                {authMe.user.email}
              </div>
              <div className="mt-2 flex items-center justify-between gap-1">
                <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700 uppercase">
                  {authMe.user.role === "system_admin" ? "SYS ADMIN" : authMe.user.role}
                </span>
                {authMe.authenticated ? (
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => {
                        setPwMsg(null);
                        setShowChangePw(true);
                      }}
                      className="text-[10px] font-medium text-slate-500 hover:text-indigo-600"
                      title="Change password"
                    >
                      Password
                    </button>
                    <button
                      onClick={handleLogout}
                      className="inline-flex items-center gap-1 font-medium text-slate-500 hover:text-rose-600"
                    >
                      <LogOut className="h-3 w-3" /> Out
                    </button>
                  </div>
                ) : (
                  <button
                    onClick={() => setShowLogin(true)}
                    className="inline-flex items-center gap-1 font-semibold text-indigo-600 hover:text-indigo-700"
                  >
                    <LogIn className="h-3 w-3" /> Sign in
                  </button>
                )}
              </div>
            </div>
          )}
          <div className="flex items-center justify-between px-1 text-[11px] text-slate-500">
            {isSystemAdmin ? (
              <a href="/metrics" target="_blank" rel="noreferrer" className="hover:text-indigo-600">
                Prometheus /metrics ↗
              </a>
            ) : (
              <span className="text-[10px] text-slate-400">
                {caps.isViewer ? "Read-only mode" : "Tenant workspace"}
              </span>
            )}
            <button
              onClick={refresh}
              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-slate-200/70 hover:text-slate-800"
              title="Refresh data"
            >
              <RefreshCw className="h-3 w-3" />
            </button>
          </div>
        </div>
      </aside>

      {/* Main Content Canvas (#F8FAFC) */}
      <main className="flex-1 overflow-y-auto px-6 py-6 lg:px-10 lg:py-8">
        <div className="mx-auto max-w-6xl space-y-5">
          {error && (
            <div className="flex items-center justify-between rounded-xl border border-amber-200 bg-amber-50 px-4 py-2.5 text-xs text-amber-900">
              <span>Gateway notice: {error}</span>
              <button
                onClick={refresh}
                className="font-semibold text-amber-800 underline hover:text-amber-950"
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
                organizations={concreteOrgs}
                canOperate={canOperate}
                onSwitchOrg={handleNamespaceChange}
                onNavigate={handleNavigate}
              />
            )}
            {tab === "agents" && (
              <Agents
                agents={agents}
                pods={pods}
                secrets={secrets}
                organizations={concreteOrgs}
                canOperate={canOperate}
                defaultRunnerImage={overview?.defaultRunnerImage || "pipecat-k8s/runner-base:dev"}
                initialOpenDeploy={openDeployFlag}
                onConsumeOpenDeploy={() => setOpenDeployFlag(false)}
                onSwitchOrg={handleNamespaceChange}
                onNavigate={handleNavigate}
                onRefresh={refresh}
              />
            )}
            {tab === "sessions" && (
              <Sessions sessions={sessions} canOperate={canOperate} onRefresh={refresh} />
            )}
            {tab === "secrets" && canOperate && (
              <Secrets
                secrets={secrets}
                agents={agents}
                organizations={concreteOrgs}
                canOperate={canOperate}
                onSwitchOrg={handleNamespaceChange}
                onRefresh={refresh}
              />
            )}
            {tab === "webhooks" && (
              <Webhooks
                isSystemAdmin={isSystemAdmin}
                canOperate={canOperate}
                organizations={concreteOrgs}
              />
            )}
            {tab === "sip" && canOperate && (
              <Sip agents={agents} isSystemAdmin={isSystemAdmin} />
            )}
            {tab === "organizations" && (
              <Organizations
                isSystemAdmin={isSystemAdmin}
                defaultNamespace={defaultNs}
                onSwitchOrg={handleNamespaceChange}
              />
            )}
            {tab === "apikeys" && (
              <ApiKeys organizations={concreteOrgs} caps={caps} />
            )}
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
                onSwitchOrg={handleNamespaceChange}
                onRefresh={refresh}
              />
            )}
          </div>
        </div>
      </main>

      {/* Cmd+K Command Palette */}
      <Modal
        open={cmdOpen}
        title="Quick Navigation"
        subtitle="Jump to any page or switch active organization."
        onClose={() => setCmdOpen(false)}
        maxWidth="max-w-lg"
      >
        <div className="space-y-4">
          <div className="relative">
            <Search className="pointer-events-none absolute top-1/2 left-3 h-4 w-4 -translate-y-1/2 text-slate-400" />
            <input
              autoFocus
              value={cmdQuery}
              onChange={(e) => setCmdQuery(e.target.value)}
              placeholder="Type a page or organization name..."
              className="w-full rounded-lg border border-slate-300 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </div>

          {cmdMatches.length > 0 && (
            <div className="space-y-1">
              <div className="text-[10px] font-semibold tracking-wider text-slate-400 uppercase">
                Pages
              </div>
              {cmdMatches.map((item) => {
                const Icon = item.icon;
                return (
                  <button
                    key={item.id}
                    onClick={() => {
                      setTab(item.id);
                      setCmdOpen(false);
                    }}
                    className="flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-xs font-medium text-slate-700 hover:bg-indigo-50 hover:text-indigo-700"
                  >
                    <Icon className="h-4 w-4 text-slate-400" />
                    {item.label}
                  </button>
                );
              })}
            </div>
          )}

          {orgMatches.length > 0 && (
            <div className="space-y-1">
              <div className="text-[10px] font-semibold tracking-wider text-slate-400 uppercase">
                Switch Organization
              </div>
              {orgMatches.map((o) => (
                <button
                  key={o.namespace}
                  onClick={() => {
                    handleNamespaceChange(o.namespace);
                    setCmdOpen(false);
                  }}
                  className="flex w-full items-center justify-between rounded-lg px-3 py-2 text-xs font-medium text-slate-700 hover:bg-indigo-50 hover:text-indigo-700"
                >
                  <span className="inline-flex items-center gap-2">
                    <Activity className="h-3.5 w-3.5 text-slate-400" />
                    {o.label}
                  </span>
                  <span className="font-mono text-[10px] text-slate-400">{o.namespace}</span>
                </button>
              ))}
            </div>
          )}
        </div>
      </Modal>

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
            <div className="rounded-lg border border-indigo-200 bg-indigo-50 p-2.5 text-xs text-indigo-800">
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
              className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-medium text-slate-700">New password (min 6 chars)</span>
            <input
              type="password"
              minLength={6}
              value={newPw}
              onChange={(e) => setNewPw(e.target.value)}
              required
              className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        </form>
      </Modal>
    </div>
  );
}
