import { useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  Circle,
  Gauge,
  Layers,
  LayoutGrid,
  List,
  Mic,
  PhoneCall,
  Plus,
  Server,
  Sparkles,
  Tag,
  Terminal,
  X
} from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type ClusterOverview,
  podDisplayState,
  type PodSummary,
  type SecretSetSummary,
  type SessionAnalytics,
  type SessionRecord
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import {
  EmptyState,
  KpiSkeleton,
  ScopeGuardBanner,
  SegmentedPoolBar,
  formatRelativeTime,
  type OrgOption
} from "../components/ui";

interface Props {
  overview: ClusterOverview | null;
  agents: AgentResponse[];
  pods: PodSummary[];
  sessions: SessionRecord[];
  secrets: SecretSetSummary[];
  organizations: OrgOption[];
  canOperate: boolean;
  initialLoading: boolean;
  onSwitchOrg: (ns: string) => void;
  onNavigate: (tab: string, opts?: { openDeploy?: boolean; statusFilter?: string }) => void;
  onOpenPlayground: (agentName: string) => void;
  onInspectPodLogs: (podName: string, podNamespace: string) => void;
}

function shortSid(sid: string): string {
  const clean = sid.replace(/^sess_/, "");
  return clean.slice(0, 8);
}

export function Overview({
  overview,
  agents,
  pods,
  sessions,
  secrets,
  organizations,
  canOperate,
  initialLoading,
  onSwitchOrg,
  onNavigate,
  onOpenPlayground,
  onInspectPodLogs
}: Props) {
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";
  const [analytics, setAnalytics] = useState<SessionAnalytics | null>(null);
  const [podFilter, setPodFilter] = useState<string>("all");
  const [podView, setPodView] = useState<"cards" | "table">("cards");
  const [checklistDismissed, setChecklistDismissed] = useState(() => {
    try {
      return window.localStorage.getItem("voiceplane_onboarding_dismissed") === "1";
    } catch {
      return false;
    }
  });

  useEffect(() => {
    const controller = new AbortController();
    api
      .getSessionAnalytics(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) setAnalytics(res);
      })
      .catch((err) => {
        if (
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setAnalytics(null);
      });
    return () => {
      controller.abort();
    };
  }, [activeNs, overview?.totalSessions, overview?.activeSessions]);

  const checklistSteps = useMemo(
    () => [
      {
        id: "secrets",
        label: "Configure an AI Provider Secret",
        done: secrets.length > 0,
        cta: "AI Providers",
        onClick: () => onNavigate("secrets")
      },
      {
        id: "agent",
        label: "Deploy your first Voice Agent",
        done: agents.length > 0,
        cta: "Deploy Agent",
        onClick: () => onNavigate("agents", { openDeploy: true })
      },
      {
        id: "call",
        label: "Run a test call in Voice Playground",
        done: (overview?.totalSessions ?? sessions.length) > 0,
        cta: "Open Playground",
        onClick: () => onNavigate("playground")
      }
    ],
    [secrets.length, agents.length, overview?.totalSessions, sessions.length, onNavigate]
  );

  const completedSteps = checklistSteps.filter((s) => s.done).length;
  const showChecklist =
    !initialLoading && !checklistDismissed && canOperate && !isAllOrgs && completedSteps < checklistSteps.length;

  const warmPods = overview?.warmPods ?? 0;
  const activePods = overview?.activePods ?? 0;
  const activeSessions = overview?.activeSessions ?? 0;
  const totalAgents = overview?.totalAgents ?? agents.length;
  const totalSessions = overview?.totalSessions ?? sessions.length;

  const completedCount = analytics?.completedSessions ?? 0;
  const errorCount = analytics?.errorSessions ?? 0;
  const finishedTotal = completedCount + errorCount;
  const successRatePct =
    finishedTotal > 0 ? Math.round((completedCount / finishedTotal) * 1000) / 10 : null;

  const kpis = [
    {
      label: "Pre-Warmed Pods",
      value: String(warmPods),
      sub:
        warmPods > 0
          ? "Ready for instant warm claim"
          : totalAgents > 0
            ? "No warm pods — cold-start risk"
            : "Scale minAgents >= 1 to warm",
      warn: warmPods === 0 && totalAgents > 0,
      icon: Sparkles,
      iconCls: "bg-emerald-50 text-emerald-600",
      onClick: () => onNavigate("agents")
    },
    {
      label: "Active Sessions",
      value: String(activeSessions),
      sub: `${activePods} pod${activePods === 1 ? "" : "s"} handling live traffic`,
      warn: false,
      icon: PhoneCall,
      iconCls: "bg-indigo-50 text-indigo-600",
      onClick: () => onNavigate("sessions", { statusFilter: "active" })
    },
    {
      label: "Avg TTFB / TTFA",
      value: analytics?.avgTtfbMs != null ? `${analytics.avgTtfbMs}ms` : "—",
      sub:
        analytics?.avgTtfaMs != null
          ? `TTFA ${analytics.avgTtfaMs}ms${successRatePct != null ? ` · ${successRatePct}% OK` : ""}`
          : successRatePct != null
            ? `${successRatePct}% session success rate`
            : "Awaiting voice telemetry",
      warn: false,
      icon: Gauge,
      iconCls: "bg-sky-50 text-sky-600",
      onClick: () => onNavigate("sessions")
    },
    {
      label: "Deployed Agents",
      value: String(totalAgents),
      sub: `${totalSessions.toLocaleString()} total sessions`,
      warn: false,
      icon: Layers,
      iconCls: "bg-violet-50 text-violet-600",
      onClick: () => onNavigate("agents")
    }
  ];

  const podCounts = useMemo(() => {
    const c = { all: pods.length, warm: 0, active: 0, draining: 0, pending: 0, terminating: 0 };
    for (const p of pods) {
      const state = podDisplayState(p);
      if (state in c && state !== "all") c[state as keyof typeof c]++;
    }
    return c;
  }, [pods]);

  const filteredPods = useMemo(
    () => (podFilter === "all" ? pods : pods.filter((p) => podDisplayState(p) === podFilter)),
    [pods, podFilter]
  );

  const recentSessions = useMemo(() => sessions.slice(0, 5), [sessions]);

  return (
    <div className="space-y-6">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to deploy new agents or configure secrets."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Overview</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Real-time warm-pool readiness, agent saturation, and voice session telemetry.
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2.5">
          <span
            className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border px-3 py-1.5 text-xs font-medium ${
              overview?.livekitEnabled
                ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                : "border-slate-200 bg-slate-100 text-slate-600"
            }`}
          >
            <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
            {overview?.livekitEnabled ? "LiveKit SFU Connected" : "LiveKit SFU Disabled"}
          </span>
          {canOperate && (
            <button
              type="button"
              onClick={() => onNavigate("agents", { openDeploy: true })}
              disabled={isAllOrgs}
              title={isAllOrgs ? "Select a specific organization to deploy an agent" : undefined}
              className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Plus className="h-3.5 w-3.5" /> Deploy Agent
            </button>
          )}
        </div>
      </div>

      {/* Onboarding Checklist (shown only when workspace setup is incomplete) */}
      {showChecklist && (
        <div className="rounded-xl border border-indigo-200 bg-indigo-50/40 p-4 shadow-2xs">
          <div className="flex items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-slate-900">
                Get Started ({completedSteps}/{checklistSteps.length} completed)
              </h2>
              <p className="text-xs text-slate-600">
                Complete these steps to take your first self-hosted voice AI agent live.
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                localStorage.setItem("voiceplane_onboarding_dismissed", "1");
                setChecklistDismissed(true);
              }}
              aria-label="Dismiss checklist"
              className="flex h-7 w-7 items-center justify-center rounded-lg text-slate-400 hover:bg-white hover:text-slate-700"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="mt-3 grid grid-cols-1 gap-2.5 md:grid-cols-3">
            {checklistSteps.map((step) => (
              <div
                key={step.id}
                className="flex items-center justify-between gap-3 rounded-lg border border-slate-200 bg-white px-3.5 py-2.5"
              >
                <div className="flex min-w-0 items-center gap-2 text-xs">
                  {step.done ? (
                    <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
                  ) : (
                    <Circle className="h-4 w-4 shrink-0 text-slate-300" />
                  )}
                  <span
                    className={`truncate font-medium ${
                      step.done ? "text-slate-400 line-through" : "text-slate-800"
                    }`}
                  >
                    {step.label}
                  </span>
                </div>
                {!step.done && (
                  <button
                    type="button"
                    onClick={step.onClick}
                    className="shrink-0 whitespace-nowrap text-xs font-semibold text-indigo-600 hover:text-indigo-700"
                  >
                    {step.cta} →
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Actionable KPI Strip */}
      {initialLoading ? (
        <KpiSkeleton count={4} />
      ) : (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {kpis.map((kpi) => {
            const Icon = kpi.icon;
            return (
              <button
                key={kpi.label}
                type="button"
                onClick={kpi.onClick}
                className="group rounded-xl border border-slate-200 bg-white p-5 text-left shadow-2xs transition hover:border-indigo-300 hover:shadow-xs"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-slate-500">{kpi.label}</span>
                  <span
                    className={`flex h-7 w-7 items-center justify-center rounded-lg ${kpi.iconCls}`}
                  >
                    <Icon className="h-3.5 w-3.5" />
                  </span>
                </div>
                <div className="mt-2.5 text-3xl font-bold tracking-tight text-slate-900 tabular-nums">
                  {kpi.value}
                </div>
                <div
                  className={`mt-1.5 flex items-center gap-1 text-xs ${
                    kpi.warn ? "font-medium text-amber-700" : "text-slate-500"
                  }`}
                >
                  {kpi.warn && <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-500" />}
                  <span className="truncate">{kpi.sub}</span>
                </div>
              </button>
            );
          })}
        </div>
      )}

      {/* Operational Insights Row: Pool Capacity Matrix + Call Health */}
      {!initialLoading && (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
          {/* Agent Pool Readiness Matrix (2/3) */}
          <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs lg:col-span-2">
            <div className="flex items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-slate-900">Agent Pool Readiness</h2>
                <p className="text-xs text-slate-500">
                  Live saturation across deployed voice agents.
                </p>
              </div>
              <button
                type="button"
                onClick={() => onNavigate("agents")}
                className="inline-flex min-h-[26px] items-center gap-1 whitespace-nowrap rounded px-1 text-xs font-medium text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700"
              >
                Manage agents <ArrowRight className="h-3.5 w-3.5" />
              </button>
            </div>

            {agents.length === 0 ? (
              <div className="mt-4 rounded-lg border border-dashed border-slate-200 bg-slate-50/70 p-6 text-center text-xs text-slate-500">
                No agents deployed yet. Deploy a VoiceAgent to view pool saturation here.
              </div>
            ) : (
              <div className="mt-3 divide-y divide-slate-100">
                {agents.slice(0, 6).map((a) => {
                  const coldRisk = a.spec.scaling.minAgents > 0 && a.counts.warm === 0;
                  return (
                    <div
                      key={`${a.namespace}/${a.name}`}
                      className="flex flex-wrap items-center justify-between gap-3 py-2.5 text-xs"
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <span className="truncate font-semibold text-slate-900">{a.name}</span>
                        <span className="whitespace-nowrap rounded bg-indigo-50 px-1.5 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                          {a.spec.transports.default}
                        </span>
                        {coldRisk && (
                          <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800">
                            <AlertTriangle className="h-3 w-3" /> Cold risk
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-3">
                        <SegmentedPoolBar
                          warm={a.counts.warm}
                          active={a.counts.active}
                          draining={a.counts.draining}
                          pending={a.counts.pending}
                          max={a.spec.scaling.maxAgents}
                        />
                        {canOperate && !isAllOrgs && (
                          <button
                            type="button"
                            onClick={() => onOpenPlayground(a.name)}
                            className="inline-flex h-7 items-center gap-1 whitespace-nowrap rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                          >
                            <Mic className="h-3 w-3" /> Test
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Voice Telemetry & Call Health (1/3) */}
          <div className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs">
            <div>
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-sm font-semibold text-slate-900">Voice Call Health</h2>
                <Activity className="h-4 w-4 text-slate-400" />
              </div>
              <div className="mt-4">
                <div className="flex items-baseline justify-between">
                  <span className="text-xs text-slate-500">Session Success Rate</span>
                  <span className="font-mono text-lg font-bold text-slate-900 tabular-nums">
                    {successRatePct != null ? `${successRatePct}%` : "—"}
                  </span>
                </div>
                <div className="mt-2 flex h-2 overflow-hidden rounded-full bg-slate-100">
                  {finishedTotal > 0 && (
                    <>
                      <div
                        style={{ width: `${(completedCount / finishedTotal) * 100}%` }}
                        className="bg-emerald-500"
                        title={`Completed: ${completedCount}`}
                      />
                      <div
                        style={{ width: `${(errorCount / finishedTotal) * 100}%` }}
                        className="bg-rose-500"
                        title={`Errors: ${errorCount}`}
                      />
                    </>
                  )}
                </div>
                <div className="mt-1.5 flex items-center justify-between text-[11px] text-slate-500 tabular-nums">
                  <span>{completedCount.toLocaleString()} completed</span>
                  <span className={errorCount > 0 ? "font-medium text-rose-600" : ""}>
                    {errorCount.toLocaleString()} errors
                  </span>
                </div>
              </div>
            </div>

            <div className="mt-4 grid grid-cols-2 gap-2.5 border-t border-slate-100 pt-3.5 text-xs">
              <div>
                <div className="text-[11px] text-slate-500">Avg Duration</div>
                <div className="mt-0.5 font-mono font-semibold text-slate-900 tabular-nums">
                  {analytics ? `${(analytics.avgDurationMs / 1000).toFixed(1)}s` : "—"}
                </div>
              </div>
              <div>
                <div className="text-[11px] text-slate-500">LLM Tokens</div>
                <div className="mt-0.5 font-mono font-semibold text-slate-900 tabular-nums">
                  {analytics ? analytics.totalLlmTokens.toLocaleString() : "—"}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Filterable Live Pod Pool State Machine */}
      <div className="space-y-3.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-3">
            <h2 className="text-base font-semibold text-slate-900">Live Pod Pool</h2>
            <div className="inline-flex flex-wrap rounded-lg border border-slate-200 bg-white p-0.5 text-xs shadow-2xs">
              {(
                [
                  { id: "all", label: "All", count: podCounts.all },
                  { id: "warm", label: "Warm", count: podCounts.warm },
                  { id: "active", label: "Active", count: podCounts.active },
                  { id: "draining", label: "Draining", count: podCounts.draining },
                  { id: "pending", label: "Pending", count: podCounts.pending },
                  { id: "terminating", label: "Terminating", count: podCounts.terminating }
                ] as const
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setPodFilter(f.id)}
                  className={`rounded-md px-2.5 py-1 font-medium whitespace-nowrap transition ${
                    podFilter === f.id
                      ? "bg-indigo-600 text-white"
                      : "text-slate-600 hover:bg-slate-100"
                  }`}
                >
                  {f.label} <span className="opacity-75 tabular-nums">({f.count})</span>
                </button>
              ))}
            </div>
          </div>

          <div className="inline-flex rounded-lg border border-slate-200 bg-white p-0.5 shadow-2xs">
            <button
              type="button"
              onClick={() => setPodView("cards")}
              aria-label="Card view"
              aria-pressed={podView === "cards"}
              className={`flex h-7 w-7 items-center justify-center rounded-md transition ${
                podView === "cards"
                  ? "bg-slate-100 text-slate-900"
                  : "text-slate-400 hover:text-slate-700"
              }`}
            >
              <LayoutGrid className="h-3.5 w-3.5" />
            </button>
            <button
              type="button"
              onClick={() => setPodView("table")}
              aria-label="Table view"
              aria-pressed={podView === "table"}
              className={`flex h-7 w-7 items-center justify-center rounded-md transition ${
                podView === "table"
                  ? "bg-slate-100 text-slate-900"
                  : "text-slate-400 hover:text-slate-700"
              }`}
            >
              <List className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>

        {filteredPods.length === 0 ? (
          <EmptyState
            icon={Layers}
            title={pods.length === 0 ? "No agent pods running yet" : `No ${podFilter} pods`}
            description={
              pods.length === 0 ? (
                <>
                  Deploy a <code className="rounded bg-slate-100 px-1.5 py-0.5">VoiceAgent</code>{" "}
                  with <code className="rounded bg-slate-100 px-1.5 py-0.5">minAgents &gt;= 1</code>{" "}
                  to maintain instant warm pods.
                </>
              ) : (
                "Try switching the pod state filter above to view all running pods."
              )
            }
            action={
              pods.length === 0 && canOperate && !isAllOrgs ? (
                <button
                  type="button"
                  onClick={() => onNavigate("agents", { openDeploy: true })}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
                >
                  <Plus className="h-3.5 w-3.5" /> Deploy First Agent
                </button>
              ) : undefined
            }
          />
        ) : podView === "table" ? (
          <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                  <tr>
                    <th className="px-4 py-2.5">Pod</th>
                    <th className="px-4 py-2.5">Agent</th>
                    <th className="px-4 py-2.5">Revision</th>
                    <th className="px-4 py-2.5">Pod IP</th>
                    <th className="px-4 py-2.5">State</th>
                    <th className="px-4 py-2.5 text-right">Logs</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200/80">
                  {filteredPods.map((pod) => (
                    <tr key={`${pod.namespace}/${pod.name}`} className="hover:bg-slate-50/70">
                      <td className="whitespace-nowrap px-4 py-2.5 font-mono font-medium text-slate-800">
                        {pod.name}
                      </td>
                      <td className="whitespace-nowrap px-4 py-2.5 text-slate-700">
                        {pod.agentName}
                      </td>
                      <td className="whitespace-nowrap px-4 py-2.5">
                        <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                          rev-{pod.revision.slice(0, 7)}
                        </span>
                      </td>
                      <td className="whitespace-nowrap px-4 py-2.5 font-mono text-slate-500">
                        {pod.podIp || "assigning..."}
                      </td>
                      <td className="whitespace-nowrap px-4 py-2.5">
                        <StatusBadge status={podDisplayState(pod)} />
                      </td>
                      <td className="whitespace-nowrap px-4 py-2.5 text-right">
                        <button
                          type="button"
                          onClick={() => onInspectPodLogs(pod.name, pod.namespace)}
                          className="inline-flex h-7 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                        >
                          <Terminal className="h-3 w-3" /> Logs
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {filteredPods.map((pod) => (
              <div
                key={`${pod.namespace}/${pod.name}`}
                className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs transition hover:border-slate-300"
              >
                <div>
                  <div className="space-y-2">
                    <div
                      title={pod.name}
                      className="truncate rounded-md bg-slate-100 px-2 py-1 font-mono text-[11px] font-medium text-slate-800"
                    >
                      {pod.name}
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex min-w-0 items-center gap-1.5 text-xs">
                        <Layers className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                        <span className="truncate font-medium text-slate-800">{pod.agentName}</span>
                      </span>
                      <StatusBadge status={podDisplayState(pod)} />
                    </div>
                  </div>
                  <div className="mt-2.5 space-y-1.5 text-xs text-slate-600">
                    <div className="flex items-center gap-2">
                      <Tag className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                      <span className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                        rev-{pod.revision.slice(0, 7)}
                      </span>
                      {isAllOrgs && (
                        <span className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                          {pod.namespace}
                        </span>
                      )}
                    </div>
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex items-center gap-2 font-mono text-slate-500">
                        <Server className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                        {pod.podIp || "assigning..."}
                      </span>
                      {pod.sessionId && (
                        <span
                          title={pod.sessionId}
                          className="whitespace-nowrap font-mono text-[11px] font-medium text-indigo-600"
                        >
                          sid:{shortSid(pod.sessionId)}
                        </span>
                      )}
                    </div>
                  </div>
                </div>
                <div className="mt-3 border-t border-slate-100 pt-2.5">
                  <button
                    type="button"
                    onClick={() => onInspectPodLogs(pod.name, pod.namespace)}
                    className="inline-flex min-h-[28px] items-center gap-1 rounded px-1 text-xs font-medium text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700"
                  >
                    View Logs <ArrowRight className="h-3 w-3" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Recent Sessions Strip */}
      {recentSessions.length > 0 && (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3">
            <h2 className="text-sm font-semibold text-slate-900">Recent Sessions</h2>
            <button
              type="button"
              onClick={() => onNavigate("sessions")}
              className="inline-flex min-h-[26px] items-center gap-1 rounded px-1 text-xs font-medium text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700"
            >
              View all sessions <ArrowRight className="h-3.5 w-3.5" />
            </button>
          </div>
          <div className="divide-y divide-slate-100">
            {recentSessions.map((s) => (
              <div
                key={s.sessionId}
                className="flex flex-wrap items-center justify-between gap-3 px-5 py-2.5 text-xs hover:bg-slate-50/60"
              >
                <div className="flex min-w-0 items-center gap-2.5">
                  <StatusBadge status={s.status} />
                  <span className="truncate font-semibold text-slate-900">{s.agentName}</span>
                  <span className="whitespace-nowrap rounded bg-indigo-50 px-1.5 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                    {s.transport}
                  </span>
                  <span className="hidden font-mono text-[11px] text-slate-400 sm:inline">
                    {s.sessionId.slice(0, 13)}
                  </span>
                </div>
                <div className="flex items-center gap-3 text-slate-500">
                  <span className="whitespace-nowrap font-mono tabular-nums">
                    {s.durationMs != null ? `${(s.durationMs / 1000).toFixed(1)}s` : "Live"}
                  </span>
                  <span
                    title={new Date(s.startedAt).toLocaleString()}
                    className="whitespace-nowrap tabular-nums"
                  >
                    {formatRelativeTime(s.startedAt)}
                  </span>
                  <button
                    type="button"
                    onClick={() => onInspectPodLogs(s.podName, s.namespace)}
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-slate-200 bg-white px-2 text-xs font-medium text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                  >
                    <Terminal className="h-3 w-3" /> Logs
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
