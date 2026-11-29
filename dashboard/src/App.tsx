import { Suspense, lazy, useCallback, useEffect, useMemo, useState } from "react";
import { ChevronRight, Menu, Pause, RefreshCw } from "lucide-react";
import { api, getActiveNamespace, setActiveNamespace } from "./api/client";
import { ChangePasswordModal } from "./app/ChangePasswordModal";
import { CommandPalette, buildPaletteEntries } from "./app/CommandPalette";
import { readRouteFromUrl, writeRouteToUrl } from "./app/routing";
import { SidebarContent, buildNavGroups } from "./app/Sidebar";
import { useAuthSession } from "./app/useAuthSession";
import { useClusterData } from "./app/useClusterData";
import { getRoleCapabilities } from "./auth/permissions";
import { PodLogDrawer, type LogTarget } from "./components/PodLogDrawer";
import { useToast } from "./components/Toast";
import { ConfirmDialog, type OrgOption } from "./components/ui";

const Agents = lazy(() => import("./pages/Agents").then((m) => ({ default: m.Agents })));
const ApiKeys = lazy(() => import("./pages/ApiKeys").then((m) => ({ default: m.ApiKeys })));
const AuditLogs = lazy(() => import("./pages/AuditLogs").then((m) => ({ default: m.AuditLogs })));
const Login = lazy(() => import("./pages/Login").then((m) => ({ default: m.Login })));
const Organizations = lazy(() =>
  import("./pages/Organizations").then((m) => ({ default: m.Organizations }))
);
const Overview = lazy(() => import("./pages/Overview").then((m) => ({ default: m.Overview })));
const Playground = lazy(() =>
  import("./pages/Playground").then((m) => ({ default: m.Playground }))
);
const Secrets = lazy(() => import("./pages/Secrets").then((m) => ({ default: m.Secrets })));
const Sessions = lazy(() => import("./pages/Sessions").then((m) => ({ default: m.Sessions })));
const Sip = lazy(() => import("./pages/Sip").then((m) => ({ default: m.Sip })));
const Users = lazy(() => import("./pages/Users").then((m) => ({ default: m.Users })));
const Webhooks = lazy(() => import("./pages/Webhooks").then((m) => ({ default: m.Webhooks })));

function PageFallback() {
  return (
    <div className="flex min-h-[240px] items-center justify-center text-xs text-slate-500">
      Loading view…
    </div>
  );
}

export default function App() {
  const toast = useToast();

  const [rawTab, setTabState] = useState(() => readRouteFromUrl().tab);
  const [openDeployFlag, setOpenDeployFlag] = useState(false);
  const [playgroundAgent, setPlaygroundAgent] = useState<string | null>(null);
  const [currentPlaygroundAgent, setCurrentPlaygroundAgent] = useState<string | null>(null);
  const [sessionsStatusFilter, setSessionsStatusFilter] = useState<string | null>(null);

  const [activeNs, setActiveNs] = useState<string>(() => {
    const urlOrg = readRouteFromUrl().org;
    if (urlOrg) {
      setActiveNamespace(urlOrg);
      return urlOrg;
    }
    return getActiveNamespace();
  });

  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  // The mobile slide-over closes on Escape, like every other overlay in the dashboard.
  useEffect(() => {
    if (!mobileNavOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMobileNavOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mobileNavOpen]);
  const [logTarget, setLogTarget] = useState<LogTarget | null>(null);

  const [playgroundCallActive, setPlaygroundCallActive] = useState(false);
  const [pendingNavAction, setPendingNavAction] = useState<{
    label: string;
    run: () => void;
  } | null>(null);

  const [cmdOpen, setCmdOpen] = useState(false);
  const [showChangePw, setShowChangePw] = useState(false);

  const {
    authConfig,
    authMe,
    authChecked,
    authError,
    showLogin,
    setShowLogin,
    projects,
    checkAuth,
    markSignedOut
  } = useAuthSession(setActiveNs);

  const caps = getRoleCapabilities(authMe?.user.role);
  const { isSystemAdmin, canAdmin: isAdmin, canOperate } = caps;

  const navGroups = useMemo(
    () => buildNavGroups({ canOperate, canAdmin: isAdmin }),
    [canOperate, isAdmin]
  );
  const flatNavItems = useMemo(() => navGroups.flatMap((g) => g.items), [navGroups]);
  const tab = authMe && !flatNavItems.some((item) => item.id === rawTab) ? "overview" : rawTab;

  const handleUnauthorized = useCallback(() => setShowLogin(true), [setShowLogin]);
  const handleConsumeOpenDeploy = useCallback(() => setOpenDeployFlag(false), []);
  const handleConsumeStatusFilter = useCallback(() => setSessionsStatusFilter(null), []);
  const handleConsumeInitialAgent = useCallback(() => setPlaygroundAgent(null), []);
  const handleInspectPodLogs = useCallback(
    (name: string, namespace: string) => setLogTarget({ name, namespace }),
    []
  );

  const {
    overview,
    agents,
    pods,
    sessions,
    secrets,
    initialLoading,
    syncing,
    lastSyncedAt,
    error,
    refresh,
    liveSyncPaused,
    setLiveSyncPaused,
    pollIntervalMs,
    manualRefreshSeq
  } = useClusterData({
    authChecked,
    showLogin,
    canOperate,
    activeNs,
    tab,
    paletteOpen: cmdOpen,
    logDrawerOpen: logTarget !== null,
    onUnauthorized: handleUnauthorized
  });
  const pollIntervalLabel = `${Math.round(pollIntervalMs / 1000)}s`;

  const handleRefresh = useCallback(() => {
    void refresh();
  }, [refresh]);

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
      const switchingPlaygroundAgent =
        tab === "playground" &&
        nextTab === "playground" &&
        Boolean(opts?.agentName && opts.agentName !== currentPlaygroundAgent);
      if (nextTab !== tab || switchingPlaygroundAgent) {
        guardActiveCall(
          switchingPlaygroundAgent
            ? `Switch agent to '${opts?.agentName}'`
            : `Leave Voice Playground`,
          exec
        );
      } else {
        exec();
      }
    },
    [tab, currentPlaygroundAgent, guardActiveCall]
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

  const handleOpenPlayground = useCallback(
    (agentName: string) => navigateTab("playground", { agentName }),
    [navigateTab]
  );

  // Sync browser back/forward buttons (respecting active-call and tenant namespace guards)
  useEffect(() => {
    writeRouteToUrl(tab, activeNs, true);
    const onPop = () => {
      const route = readRouteFromUrl();
      const applyPop = () => {
        setTabState(route.tab);
        if (route.org && route.org !== getActiveNamespace()) {
          const allowed = authMe?.user.allowedNamespaces || ["*"];
          const canAccess =
            isSystemAdmin ||
            allowed.includes("*") ||
            (route.org !== "*" && allowed.includes(route.org));
          if (canAccess) {
            setActiveNamespace(route.org);
            setActiveNs(route.org);
          } else {
            writeRouteToUrl(route.tab, getActiveNamespace(), true);
          }
        }
      };
      if (tab === "playground" && playgroundCallActive) {
        writeRouteToUrl(tab, activeNs, true);
        setPendingNavAction({ label: "Leave Voice Playground", run: applyPop });
        return;
      }
      applyPop();
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [tab, activeNs, authMe, isSystemAdmin, playgroundCallActive]);

  // Global Cmd+K / Ctrl+K shortcut
  useEffect(() => {
    if (showLogin) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setCmdOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [showLogin]);

  async function handleLogout() {
    try {
      await api.logout();
    } catch {
      // Clear local session state even if remote logout fails or session already expired.
    } finally {
      setCmdOpen(false);
      markSignedOut();
    }
  }

  const defaultNs = authMe?.defaultNamespace || "voiceplane-agents";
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

  const paletteEntries = useMemo(
    () =>
      buildPaletteEntries({
        canOperate,
        activeNs,
        navItems: flatNavItems,
        agents,
        pods,
        orgOptions,
        navigateTab,
        onRefresh: () => {
          void refresh(true);
          toast.info("Refreshing cluster data");
        },
        onInspectPodLogs: (name, namespace) => setLogTarget({ name, namespace }),
        onSwitchOrg: handleNamespaceChange
      }),
    [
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
    ]
  );

  if (!authChecked) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 text-xs text-slate-500">
        Loading Voiceplane…
      </div>
    );
  }

  if (authError && !authConfig) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-50 p-6">
        <div className="w-full max-w-md rounded-2xl border border-rose-200 bg-white p-6 text-center shadow-sm">
          <h1 className="text-base font-semibold text-slate-900">Gateway Unreachable</h1>
          <p className="mt-2 text-xs text-slate-600">{authError}</p>
          <button
            type="button"
            onClick={() => void checkAuth()}
            className="mt-4 inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
          >
            <RefreshCw className="h-3.5 w-3.5" /> Retry Connection
          </button>
        </div>
      </div>
    );
  }

  if (showLogin) {
    return (
      <Suspense
        fallback={
          <div className="flex min-h-screen items-center justify-center bg-slate-50 text-xs text-slate-500">
            Loading Voiceplane…
          </div>
        }
      >
        <Login
          config={authConfig}
          onSuccess={async () => {
            await checkAuth();
          }}
          onCancel={!authConfig?.authRequired ? () => setShowLogin(false) : undefined}
        />
      </Suspense>
    );
  }

  const activeNavMeta = flatNavItems.find((i) => i.id === tab);
  const activeOrgMeta = orgOptions.find((o) => o.namespace === activeNs);

  const renderSidebarContent = (collapsed: boolean, isMobile = false) => (
    <SidebarContent
      collapsed={collapsed}
      isMobile={isMobile}
      navGroups={navGroups}
      tab={tab}
      activeNs={activeNs}
      orgOptions={orgOptions}
      authMe={authMe}
      caps={caps}
      onNavigate={navigateTab}
      onSwitchOrg={handleNamespaceChange}
      onOpenPalette={() => setCmdOpen(true)}
      onToggleCollapsed={() => setSidebarCollapsed((c) => !c)}
      onCloseMobile={() => setMobileNavOpen(false)}
      onChangePassword={() => setShowChangePw(true)}
      onLogout={() => void handleLogout()}
      onSignIn={() => setShowLogin(true)}
    />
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
          <aside
            role="dialog"
            aria-modal="true"
            aria-label="Navigation menu"
            className="relative z-10 flex h-full w-64 flex-col border-r border-slate-200 bg-slate-100 px-3.5 py-4 shadow-2xl"
          >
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
                  ? `Resume ${pollIntervalLabel} live polling`
                  : `Live polling every ${pollIntervalLabel} (slower while idle)${lastSyncedAt ? ` (last: ${lastSyncedAt.toLocaleTimeString()})` : ""} — click to pause`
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
              <Suspense fallback={<PageFallback />}>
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
                      overview?.defaultRunnerImage || "voiceplane/runner-base:dev"
                    }
                    initialOpenDeploy={openDeployFlag}
                    onConsumeOpenDeploy={handleConsumeOpenDeploy}
                    onSwitchOrg={handleNamespaceChange}
                    onNavigate={navigateTab}
                    onOpenPlayground={handleOpenPlayground}
                    onInspectPodLogs={handleInspectPodLogs}
                    onRefresh={handleRefresh}
                  />
                )}
                {tab === "sessions" && (
                  <Sessions
                    canOperate={canOperate}
                    liveSyncPaused={liveSyncPaused}
                    pollIntervalMs={pollIntervalMs}
                    refreshSeq={manualRefreshSeq}
                    initialStatusFilter={sessionsStatusFilter}
                    onConsumeStatusFilter={handleConsumeStatusFilter}
                    onInspectPodLogs={handleInspectPodLogs}
                    onUnauthorized={handleUnauthorized}
                  />
                )}
                {tab === "secrets" && canOperate && (
                  <Secrets
                    secrets={secrets}
                    agents={agents}
                    organizations={concreteOrgs}
                    canOperate={canOperate}
                    onSwitchOrg={handleNamespaceChange}
                    onRefresh={handleRefresh}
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
                  <Sip
                    agents={agents}
                    secrets={secrets}
                    isSystemAdmin={isSystemAdmin}
                    canAdmin={isAdmin}
                    canOperate={canOperate}
                    organizations={concreteOrgs}
                    gatewayPublicUrl={authConfig?.gatewayPublicUrl}
                    onSwitchOrg={handleNamespaceChange}
                    onRefresh={handleRefresh}
                  />
                )}
                {tab === "organizations" && (
                  <Organizations
                    isSystemAdmin={isSystemAdmin}
                    canUseDefaultNs={canUseDefaultNs}
                    defaultNamespace={defaultNs}
                    agents={agents}
                    pods={pods}
                    onSwitchOrg={handleNamespaceChange}
                  />
                )}
                {tab === "apikeys" && (
                  <ApiKeys
                    organizations={concreteOrgs}
                    caps={caps}
                    gatewayPublicUrl={authConfig?.gatewayPublicUrl}
                  />
                )}
                {tab === "users" && isAdmin && (
                  <Users
                    organizations={concreteOrgs}
                    caps={caps}
                    currentUserEmail={authMe?.user.email}
                  />
                )}
                {tab === "audit" && isAdmin && (
                  <AuditLogs activeNs={activeNs} isSystemAdmin={isSystemAdmin} />
                )}
                {tab === "playground" && canOperate && (
                  <Playground
                    agents={agents}
                    organizations={concreteOrgs}
                    initialAgent={playgroundAgent}
                    onConsumeInitialAgent={handleConsumeInitialAgent}
                    onSelectedAgentChange={setCurrentPlaygroundAgent}
                    onActiveCallChange={setPlaygroundCallActive}
                    onSwitchOrg={handleNamespaceChange}
                    onNavigate={navigateTab}
                    onInspectPodLogs={handleInspectPodLogs}
                    onRefresh={handleRefresh}
                  />
                )}
              </Suspense>
            </div>
          </div>
        </main>
      </div>

      {/* Shared Interactive Pod Logs Drawer */}
      <PodLogDrawer target={logTarget} pods={pods} onClose={() => setLogTarget(null)} />

      {/* Spotlight Cmd+K / Ctrl+K Command Palette (mounted only while open) */}
      {cmdOpen && <CommandPalette entries={paletteEntries} onClose={() => setCmdOpen(false)} />}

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

      <ChangePasswordModal open={showChangePw} onClose={() => setShowChangePw(false)} />
    </div>
  );
}
