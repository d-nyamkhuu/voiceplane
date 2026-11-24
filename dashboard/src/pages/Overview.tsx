import React, { useEffect, useState } from "react";
import {
  ArrowRight,
  CheckCircle2,
  Cpu,
  Layers,
  Plus,
  Radio,
  RefreshCw,
  Server,
  ShieldCheck,
  Tag
} from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type ClusterOverview,
  type PodSummary,
  type SessionAnalytics
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { ScopeGuardBanner, SlideOverDrawer, type OrgOption } from "../components/ui";

interface Props {
  overview: ClusterOverview | null;
  agents: AgentResponse[];
  pods: PodSummary[];
  organizations: OrgOption[];
  canOperate: boolean;
  onSwitchOrg: (ns: string) => void;
  onNavigate: (tab: string, opts?: { openDeploy?: boolean }) => void;
}

export function Overview({
  overview,
  agents,
  pods,
  organizations,
  canOperate,
  onSwitchOrg,
  onNavigate
}: Props) {
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";
  const [analytics, setAnalytics] = useState<SessionAnalytics | null>(null);
  const [logTarget, setLogTarget] = useState<{ name: string; namespace: string } | null>(null);
  const [logText, setLogText] = useState("");

  useEffect(() => {
    api
      .getSessionAnalytics()
      .then(setAnalytics)
      .catch(() => setAnalytics(null));
  }, [activeNs, overview?.totalSessions]);

  async function openLogs(podName: string, podNamespace: string) {
    setLogTarget({ name: podName, namespace: podNamespace });
    setLogText("Loading pod logs...");
    try {
      const txt = await api.getPodLogs(podName, 300, podNamespace);
      setLogText(txt || "(no log output yet)");
    } catch (err) {
      setLogText(`Error fetching logs: ${err}`);
    }
  }

  const kpis = [
    {
      label: "Pre-Warmed Pods",
      value: String(overview?.warmPods ?? 0),
      sub: "<180ms instant claim"
    },
    {
      label: "Active Calls",
      value: String(overview?.activePods ?? 0),
      sub: `${overview?.activeSessions ?? 0} live sessions`
    },
    {
      label: "Avg TTFB Latency",
      value: analytics?.avgTtfbMs != null ? `${analytics.avgTtfbMs}ms` : "—",
      sub:
        analytics && analytics.totalLlmTokens > 0
          ? `${analytics.totalLlmTokens.toLocaleString()} LLM tokens`
          : `${overview?.drainingPods ?? 0} draining pods`
    },
    {
      label: "Deployed Agents",
      value: String(overview?.totalAgents ?? agents.length),
      sub: `${(overview?.totalSessions ?? 0).toLocaleString()} total sessions`
    }
  ];

  return (
    <div className="space-y-6">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to deploy new agents or configure secrets."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Overview</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Real-time warm-pool state machine and cluster voice telemetry.
          </p>
        </div>
        <div className="flex items-center gap-2.5">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs font-medium ${
              overview?.livekitEnabled
                ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                : "border-slate-200 bg-slate-100 text-slate-600"
            }`}
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            {overview?.livekitEnabled ? "LiveKit SFU Connected" : "LiveKit SFU Disabled"}
          </span>
          {canOperate && (
            <button
              onClick={() => onNavigate("agents", { openDeploy: true })}
              disabled={isAllOrgs}
              title={isAllOrgs ? "Select a specific organization to deploy an agent" : undefined}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Plus className="h-3.5 w-3.5" /> Deploy Agent
            </button>
          )}
        </div>
      </div>

      {/* KPI Strip */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {kpis.map((kpi) => (
          <div
            key={kpi.label}
            className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs"
          >
            <div className="text-xs font-medium text-slate-500">{kpi.label}</div>
            <div className="mt-2 text-3xl font-bold tracking-tight text-slate-900 tabular-nums">
              {kpi.value}
            </div>
            <div className="mt-1 text-xs text-slate-500">{kpi.sub}</div>
          </div>
        ))}
      </div>

      {/* Live Pod Pool State Machine */}
      <div className="space-y-4">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold text-slate-900">Live Pod Pool State Machine</h2>
          <button
            onClick={() => onNavigate("agents")}
            className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:text-indigo-700"
          >
            Manage agents <ArrowRight className="h-3.5 w-3.5" />
          </button>
        </div>

        {pods.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-300 bg-white p-10 text-center">
            <Layers className="mx-auto h-7 w-7 text-slate-300" />
            <p className="mt-2 text-sm font-medium text-slate-700">No agent pods running yet</p>
            <p className="mt-1 text-xs text-slate-500">
              Deploy a <code className="rounded bg-slate-100 px-1.5 py-0.5">PipecatAgent</code>{" "}
              with <code className="rounded bg-slate-100 px-1.5 py-0.5">minAgents &gt;= 1</code> to
              maintain instant warm pods.
            </p>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {pods.map((pod) => (
              <div
                key={`${pod.namespace}/${pod.name}`}
                className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs transition hover:border-slate-300"
              >
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate rounded-md bg-slate-100 px-2 py-0.5 font-mono text-xs font-medium text-slate-800">
                      {pod.name}
                    </span>
                    <StatusBadge status={pod.state} />
                  </div>
                  <div className="mt-3 space-y-1.5 text-xs text-slate-600">
                    <div className="flex items-center gap-2">
                      <Layers className="h-3.5 w-3.5 text-slate-400" />
                      <span className="font-medium text-slate-800">{pod.agentName}</span>
                      {isAllOrgs && (
                        <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                          {pod.namespace}
                        </span>
                      )}
                    </div>
                    <div className="flex items-center gap-2">
                      <Tag className="h-3.5 w-3.5 text-slate-400" />
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                        rev-{pod.revision.slice(0, 7)}
                      </span>
                    </div>
                    <div className="flex items-center justify-between">
                      <span className="flex items-center gap-2 font-mono text-slate-500">
                        <Server className="h-3.5 w-3.5 text-slate-400" />
                        {pod.podIp || "assigning..."}
                      </span>
                      {pod.sessionId && (
                        <span className="font-mono text-[11px] font-medium text-indigo-600">
                          sid:{pod.sessionId.slice(0, 8)}
                        </span>
                      )}
                    </div>
                  </div>
                </div>
                <div className="mt-3 border-t border-slate-100 pt-2.5">
                  <button
                    onClick={() => openLogs(pod.name, pod.namespace)}
                    className="inline-flex items-center gap-1 text-xs font-medium text-indigo-600 hover:text-indigo-700"
                  >
                    View Logs <ArrowRight className="h-3 w-3" />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Cluster Capabilities */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <div className="flex items-start gap-3 rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
          <div className="rounded-lg bg-emerald-50 p-2 text-emerald-600">
            <Radio className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <div className="text-xs font-semibold text-slate-900">LiveKit WebRTC SFU</div>
            <div className="mt-0.5 truncate text-xs text-slate-500">
              {overview?.livekitEnabled
                ? overview.livekitUrl || "In-cluster SFU active"
                : "Disabled"}
            </div>
          </div>
        </div>
        <div className="flex items-start gap-3 rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
          <div className="rounded-lg bg-indigo-50 p-2 text-indigo-600">
            <Cpu className="h-4 w-4" />
          </div>
          <div>
            <div className="text-xs font-semibold text-slate-900">Multi-Transport Gateway</div>
            <div className="mt-0.5 text-xs text-slate-500">
              LiveKit, Daily, WebSocket, Twilio/Telnyx/Plivo, SmallWebRTC
            </div>
          </div>
        </div>
        <div className="flex items-start gap-3 rounded-xl border border-slate-200 bg-white p-4 shadow-2xs">
          <div className="rounded-lg bg-slate-100 p-2 text-slate-700">
            <ShieldCheck className="h-4 w-4" />
          </div>
          <div>
            <div className="text-xs font-semibold text-slate-900">100% VPC Self-Hosted</div>
            <div className="mt-0.5 text-xs text-slate-500">
              Namespace-isolated Secrets, pod-per-session isolation, OTel &amp; Prometheus
            </div>
          </div>
        </div>
      </div>

      <SlideOverDrawer
        open={Boolean(logTarget)}
        title={logTarget ? `Pod Logs` : ""}
        subtitle={logTarget ? `${logTarget.namespace} / ${logTarget.name}` : undefined}
        widthClass="max-w-2xl"
        onClose={() => setLogTarget(null)}
        footer={
          logTarget && (
            <>
              <button
                type="button"
                onClick={() => openLogs(logTarget.name, logTarget.namespace)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                <RefreshCw className="h-3.5 w-3.5" /> Refresh
              </button>
              <button
                type="button"
                onClick={() => setLogTarget(null)}
                className="rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                Close
              </button>
            </>
          )
        }
      >
        <pre className="h-full min-h-[420px] overflow-auto rounded-xl border border-slate-200 bg-slate-900 p-4 font-mono text-xs leading-relaxed text-slate-100">
          {logText}
        </pre>
      </SlideOverDrawer>
    </div>
  );
}
