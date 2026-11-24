import React from "react";
import { Activity, Cpu, Flame, Radio, Server, ShieldCheck } from "lucide-react";
import type { AgentResponse, ClusterOverview, PodSummary } from "../api/client";
import { StatusBadge } from "../components/Badges";

interface Props {
  overview: ClusterOverview | null;
  agents: AgentResponse[];
  pods: PodSummary[];
  onNavigate: (tab: string) => void;
}

export function Overview({ overview, agents, pods, onNavigate }: Props) {
  const cards = [
    {
      label: "Pre-Warmed Pods",
      value: overview?.warmPods ?? 0,
      sub: "Instant <200ms claim ready",
      icon: Flame,
      accent: "text-emerald-400"
    },
    {
      label: "Active Calls",
      value: overview?.activePods ?? 0,
      sub: `${overview?.activeSessions ?? 0} live sessions tracked`,
      icon: Radio,
      accent: "text-sky-400"
    },
    {
      label: "Draining Pods",
      value: overview?.drainingPods ?? 0,
      sub: "Zero-downtime rolling updates",
      icon: Activity,
      accent: "text-amber-400"
    },
    {
      label: "Deployed Agents",
      value: overview?.totalAgents ?? agents.length,
      sub: `${overview?.totalSessions ?? 0} total sessions`,
      icon: Server,
      accent: "text-indigo-400"
    }
  ];

  return (
    <div className="space-y-6">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {cards.map((c) => {
          const Icon = c.icon;
          return (
            <div
              key={c.label}
              className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 shadow-sm"
            >
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium uppercase tracking-wider text-slate-400">
                  {c.label}
                </span>
                <Icon className={`h-4 w-4 ${c.accent}`} />
              </div>
              <div className="mt-3 text-3xl font-semibold text-white">{c.value}</div>
              <div className="mt-1 text-xs text-slate-400">{c.sub}</div>
            </div>
          );
        })}
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5 lg:col-span-2">
          <div className="mb-4 flex items-center justify-between">
            <h2 className="text-sm font-semibold text-white">Live Pod Pool State Machine</h2>
            <button
              onClick={() => onNavigate("agents")}
              className="text-xs font-medium text-sky-400 hover:text-sky-300"
            >
              Manage agents →
            </button>
          </div>
          {pods.length === 0 ? (
            <div className="rounded-lg border border-dashed border-slate-800 p-8 text-center text-sm text-slate-400">
              No agent pods running yet. Deploy an agent with{" "}
              <code className="text-slate-200">minAgents &gt;= 1</code> to pre-warm pods.
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              {pods.map((pod) => (
                <div
                  key={pod.name}
                  className="rounded-lg border border-slate-800 bg-slate-950/70 p-3.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-xs font-medium text-slate-200">
                      {pod.name}
                    </span>
                    <StatusBadge status={pod.state} />
                  </div>
                  <div className="mt-2 flex items-center justify-between text-xs text-slate-400">
                    <span>
                      Agent: <strong className="text-slate-300">{pod.agentName}</strong>
                    </span>
                    <span className="font-mono">rev:{pod.revision.slice(0, 6)}</span>
                  </div>
                  <div className="mt-1 flex items-center justify-between text-[11px] text-slate-500">
                    <span>IP: {pod.podIp || "assigning..."}</span>
                    {pod.sessionId && (
                      <span className="font-mono text-sky-400">
                        sid:{pod.sessionId.slice(0, 8)}
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <h2 className="text-sm font-semibold text-white">Cluster Capabilities</h2>
          <div className="space-y-3 text-xs">
            <div className="flex items-start gap-3 rounded-lg bg-slate-950/60 p-3">
              <Radio className="mt-0.5 h-4 w-4 text-emerald-400" />
              <div>
                <div className="font-medium text-slate-200">LiveKit WebRTC SFU</div>
                <div className="text-slate-400">
                  {overview?.livekitEnabled
                    ? `Enabled (${overview.livekitUrl || "in-cluster"})`
                    : "Disabled"}
                </div>
              </div>
            </div>
            <div className="flex items-start gap-3 rounded-lg bg-slate-950/60 p-3">
              <Cpu className="mt-0.5 h-4 w-4 text-sky-400" />
              <div>
                <div className="font-medium text-slate-200">Multi-Transport Gateway</div>
                <div className="text-slate-400">
                  LiveKit, Daily, WebSocket, Twilio/Telnyx/Plivo/Exotel, SmallWebRTC
                </div>
              </div>
            </div>
            <div className="flex items-start gap-3 rounded-lg bg-slate-950/60 p-3">
              <ShieldCheck className="mt-0.5 h-4 w-4 text-indigo-400" />
              <div>
                <div className="font-medium text-slate-200">100% VPC Self-Hosted</div>
                <div className="text-slate-400">
                  Cluster-local Secrets, Pod-per-Session isolation, Prometheus &amp; OTel
                </div>
              </div>
            </div>
          </div>
          <button
            onClick={() => onNavigate("playground")}
            className="w-full rounded-lg bg-sky-600 px-3 py-2 text-xs font-semibold text-white hover:bg-sky-500"
          >
            Open Live Voice Playground
          </button>
        </div>
      </div>
    </div>
  );
}
