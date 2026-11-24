import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Bell,
  Cpu,
  FileCheck2,
  FolderKanban,
  Key,
  KeyRound,
  LayoutDashboard,
  LogIn,
  LogOut,
  PhoneCall,
  Radio,
  RefreshCw,
  Users as UsersIcon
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
import { Agents } from "./pages/Agents";
import { ApiKeys } from "./pages/ApiKeys";
import { AuditLogs } from "./pages/AuditLogs";
import { Governance } from "./pages/Governance";
import { Login } from "./pages/Login";
import { Overview } from "./pages/Overview";
import { Playground } from "./pages/Playground";
import { Secrets } from "./pages/Secrets";
import { Sessions } from "./pages/Sessions";
import { Users } from "./pages/Users";

export default function App() {
  const [tab, setTab] = useState("overview");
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
  const [showChangePw, setShowChangePw] = useState(false);
  const [curPw, setCurPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [pwMsg, setPwMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const loadProjects = useCallback(
    async (me: AuthMeResponse | null) => {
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
    },
    []
  );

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

  const refresh = useCallback(async () => {
    if (showLogin) return;
    try {
      const [ov, ag, pd, se, sc] = await Promise.all([
        api.getOverview(),
        api.listAgents().catch(() => []),
        api.listPods().catch(() => []),
        api.listSessions().catch(() => []),
        api.listSecrets().catch(() => [])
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
  }, [showLogin]);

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

  function handleNamespaceChange(ns: string) {
    setActiveNamespace(ns);
    setActiveNs(ns);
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

  const isSystemAdmin = !authMe || authMe.user.role === "system_admin";
  const isAdmin = isSystemAdmin || authMe?.user.role === "admin";
  const navItems = [
    { id: "overview", label: "Overview", icon: LayoutDashboard },
    { id: "agents", label: "Agents & Pools", icon: Cpu },
    { id: "sessions", label: "Sessions", icon: Activity },
    { id: "secrets", label: "AI Providers & Secrets", icon: KeyRound },
    { id: "apikeys", label: "API Keys", icon: Key },
    { id: "governance", label: "Webhooks, SIP & Orgs", icon: Bell },
    ...(isAdmin ? [{ id: "users", label: "Users & RBAC", icon: UsersIcon }] : []),
    ...(isSystemAdmin ? [{ id: "audit", label: "Audit Logs", icon: FileCheck2 }] : []),
    { id: "playground", label: "Voice Playground", icon: PhoneCall }
  ];

  const defaultNs = authMe?.defaultNamespace || "pipecat-agents";
  const allowedNs = authMe?.user.allowedNamespaces || ["*"];
  const canUseDefaultNs = isSystemAdmin || allowedNs.includes("*") || allowedNs.includes(defaultNs);
  const concreteOrgs: Array<{ label: string; namespace: string }> = [
    ...(canUseDefaultNs ? [{ label: `default (${defaultNs})`, namespace: defaultNs }] : []),
    ...projects
      .filter((p) => p.namespace !== defaultNs)
      .map((p) => ({ label: `${p.name} (${p.namespace})`, namespace: p.namespace }))
  ];
  const orgOptions: Array<{ label: string; namespace: string }> = [
    ...(isSystemAdmin ? [{ label: "All Organizations (Cluster-wide)", namespace: "*" }] : []),
    ...concreteOrgs
  ];
  if (!orgOptions.some((o) => o.namespace === activeNs)) {
    orgOptions.unshift({ label: activeNs, namespace: activeNs });
  }

  return (
    <div className="flex min-h-screen bg-slate-950 text-slate-100">
      <aside className="flex w-64 flex-col border-r border-slate-800 bg-slate-950/90 px-4 py-5">
        <div className="flex items-center gap-2.5 px-2">
          <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-sky-600">
            <Radio className="h-4 w-4 text-white" />
          </div>
          <div>
            <div className="text-sm font-bold tracking-tight text-white">pipecat-k8s</div>
            <div className="text-[10px] text-slate-400">Self-Hosted Voice Platform</div>
          </div>
        </div>

        <div className="mt-5 px-1">
          <label className="mb-1 flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
            <FolderKanban className="h-3 w-3 text-indigo-400" /> Organization / Namespace
          </label>
          <select
            value={activeNs}
            onChange={(e) => handleNamespaceChange(e.target.value)}
            className="w-full rounded-lg border border-slate-800 bg-slate-900 px-2.5 py-1.5 font-mono text-xs text-slate-200 focus:border-sky-500 focus:outline-none"
          >
            {orgOptions.map((opt) => (
              <option key={opt.namespace} value={opt.namespace}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <nav className="mt-5 flex-1 space-y-1">
          {navItems.map((item) => {
            const Icon = item.icon;
            const active = tab === item.id;
            return (
              <button
                key={item.id}
                onClick={() => setTab(item.id)}
                className={`flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-xs font-medium transition ${
                  active
                    ? "bg-sky-500/15 text-sky-300"
                    : "text-slate-400 hover:bg-slate-900 hover:text-slate-200"
                }`}
              >
                <Icon className="h-4 w-4" />
                {item.label}
              </button>
            );
          })}
        </nav>

        <div className="space-y-3 border-t border-slate-800 pt-3">
          {authMe && (
            <div className="rounded-lg bg-slate-900/80 p-2.5 text-[11px]">
              <div className="truncate font-medium text-slate-200">{authMe.user.name}</div>
              <div className="truncate font-mono text-[10px] text-slate-400">
                {authMe.user.email}
              </div>
              <div className="mt-1.5 flex items-center justify-between">
                <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-indigo-300">
                  {authMe.user.role === "system_admin" ? "SYS ADMIN" : authMe.user.role}
                </span>
                {authMe.authenticated ? (
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => {
                        setPwMsg(null);
                        setShowChangePw(true);
                      }}
                      className="text-[10px] text-slate-400 hover:text-sky-300"
                      title="Change password"
                    >
                      Password
                    </button>
                    <button
                      onClick={handleLogout}
                      className="inline-flex items-center gap-1 text-slate-400 hover:text-rose-300"
                    >
                      <LogOut className="h-3 w-3" /> Sign out
                    </button>
                  </div>
                ) : (
                  <button
                    onClick={() => setShowLogin(true)}
                    className="inline-flex items-center gap-1 text-sky-400 hover:text-sky-300"
                  >
                    <LogIn className="h-3 w-3" /> Sign in
                  </button>
                )}
              </div>
            </div>
          )}
          <a
            href="/metrics"
            target="_blank"
            rel="noreferrer"
            className="block px-1 text-[11px] text-slate-500 hover:text-slate-300"
          >
            Prometheus /metrics ↗
          </a>
        </div>
      </aside>

      <main className="flex-1 overflow-y-auto p-6 lg:p-8">
        <div className="mx-auto max-w-6xl space-y-6">
          <div className="flex items-center justify-between border-b border-slate-800/80 pb-4">
            <div className="flex items-center gap-3 text-xs text-slate-400">
              <span>
                Control Plane:{" "}
                <span className="font-mono text-emerald-400">Connected (Self-Hosted K8s)</span>
              </span>
              <span
                className={`rounded px-2 py-0.5 font-mono text-[11px] ${
                  activeNs === "*"
                    ? "bg-amber-500/15 text-amber-300"
                    : "bg-indigo-500/15 text-indigo-300"
                }`}
              >
                {activeNs === "*" ? "ALL ORGS (CLUSTER-WIDE)" : `org/ns: ${activeNs}`}
              </span>
            </div>
            <button
              onClick={refresh}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
            >
              <RefreshCw className="h-3.5 w-3.5" /> Refresh
            </button>
          </div>

          {error && (
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-200">
              Gateway notice: {error}
            </div>
          )}

          <div key={activeNs}>
            {tab === "overview" && (
              <Overview overview={overview} agents={agents} pods={pods} onNavigate={setTab} />
            )}
            {tab === "agents" && (
              <Agents
                agents={agents}
                pods={pods}
                organizations={concreteOrgs}
                onRefresh={refresh}
              />
            )}
            {tab === "sessions" && <Sessions sessions={sessions} onRefresh={refresh} />}
            {tab === "secrets" && (
              <Secrets
                secrets={secrets}
                agents={agents}
                organizations={concreteOrgs}
                onRefresh={refresh}
              />
            )}
            {tab === "apikeys" && <ApiKeys />}
            {tab === "governance" && <Governance />}
            {tab === "users" && <Users />}
            {tab === "audit" && <AuditLogs />}
            {tab === "playground" && <Playground agents={agents} onRefresh={refresh} />}
          </div>
        </div>
      </main>
      {showChangePw && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <form
            onSubmit={handleChangePassword}
            className="w-full max-w-sm space-y-4 rounded-2xl border border-slate-700 bg-slate-900 p-6"
          >
            <h2 className="text-sm font-semibold text-white">Change Password</h2>
            {pwMsg && (
              <div className="rounded-lg border border-sky-500/40 bg-sky-500/10 p-2.5 text-xs text-sky-200">
                {pwMsg}
              </div>
            )}
            <input
              type="password"
              placeholder="Current password"
              value={curPw}
              onChange={(e) => setCurPw(e.target.value)}
              required
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
            />
            <input
              type="password"
              placeholder="New password (min 6 chars)"
              minLength={6}
              value={newPw}
              onChange={(e) => setNewPw(e.target.value)}
              required
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
            />
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setShowChangePw(false)}
                className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300"
              >
                Cancel
              </button>
              <button
                type="submit"
                className="rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
              >
                Update Password
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
