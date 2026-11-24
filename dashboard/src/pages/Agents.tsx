import React, { useState } from "react";
import { Pencil, Plus, RefreshCw, Terminal, Trash2 } from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type PodSummary
} from "../api/client";
import { StatusBadge } from "../components/Badges";

interface Props {
  agents: AgentResponse[];
  pods: PodSummary[];
  organizations: Array<{ label: string; namespace: string }>;
  onRefresh: () => void;
}

export function Agents({ agents, pods, organizations, onRefresh }: Props) {
  const activeNs = getActiveNamespace();
  const defaultTargetNs =
    activeNs === "*" ? organizations[0]?.namespace || "pipecat-agents" : activeNs;
  const [showCreate, setShowCreate] = useState(false);
  const [editing, setEditing] = useState(false);
  const [targetNs, setTargetNs] = useState(defaultTargetNs);
  const [name, setName] = useState("example-livekit-agent");
  const [image, setImage] = useState("pipecat-k8s/example-livekit-agent:dev");
  const [minAgents, setMinAgents] = useState(1);
  const [maxAgents, setMaxAgents] = useState(5);
  const [reusePolicy, setReusePolicy] = useState<"Never" | "Cooldown">("Never");
  const [cooldownSeconds, setCooldownSeconds] = useState(300);
  const [profile, setProfile] = useState("agent-1x");
  const [transport, setTransport] = useState<"livekit" | "websocket" | "daily" | "smallwebrtc">(
    "livekit"
  );
  const [secretRefs, setSecretRefs] = useState("");
  const [imagePullSecrets, setImagePullSecrets] = useState("");
  const [envText, setEnvText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [logPod, setLogPod] = useState<string | null>(null);
  const [logText, setLogText] = useState<string>("");

  function openNewForm() {
    setEditing(false);
    setTargetNs(defaultTargetNs);
    setName("example-livekit-agent");
    setImage("pipecat-k8s/example-livekit-agent:dev");
    setMinAgents(1);
    setMaxAgents(5);
    setReusePolicy("Never");
    setCooldownSeconds(300);
    setProfile("agent-1x");
    setTransport("livekit");
    setSecretRefs("");
    setImagePullSecrets("");
    setEnvText("");
    setError(null);
    setShowCreate(true);
  }

  function openEditForm(agent: AgentResponse) {
    setEditing(true);
    setTargetNs(agent.namespace);
    setName(agent.name);
    setImage(agent.spec.image);
    setMinAgents(agent.spec.scaling.minAgents);
    setMaxAgents(agent.spec.scaling.maxAgents);
    setReusePolicy(agent.spec.scaling.reusePolicy);
    setCooldownSeconds(agent.spec.scaling.cooldownSeconds);
    setProfile(agent.spec.agentProfile);
    setTransport(agent.spec.transports.default);
    setSecretRefs((agent.spec.secretRefs || []).join(", "));
    setImagePullSecrets((agent.spec.imagePullSecrets || []).join(", "));
    setEnvText((agent.spec.env || []).map((e) => `${e.name}=${e.value}`).join("\n"));
    setError(null);
    setShowCreate(true);
  }

  async function handleDeploy(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const parsedEnv: Array<{ name: string; value: string }> = [];
      for (const line of envText.split("\n")) {
        const idx = line.indexOf("=");
        if (idx > 0) {
          const k = line.slice(0, idx).trim();
          const v = line.slice(idx + 1).trim();
          if (k) parsedEnv.push({ name: k, value: v });
        }
      }
      await api.upsertAgent(
        name.trim(),
        {
          image: image.trim(),
          agentProfile: profile,
          scaling: {
            minAgents,
            maxAgents,
            cooldownSeconds,
            reusePolicy,
            coldStartTimeoutSeconds: 60
          },
          transports: { default: transport },
          secretRefs: secretRefs
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
          imagePullSecrets: imagePullSecrets
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
          env: parsedEnv
        },
        targetNs
      );
      setShowCreate(false);
      onRefresh();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleScale(agent: AgentResponse, deltaMin: number) {
    const nextMin = Math.max(
      0,
      Math.min(agent.spec.scaling.maxAgents, agent.spec.scaling.minAgents + deltaMin)
    );
    await api.scaleAgent(agent.name, nextMin, agent.spec.scaling.maxAgents, agent.namespace);
    onRefresh();
  }

  async function handleDelete(agent: AgentResponse) {
    if (!confirm(`Delete agent '${agent.name}' in namespace '${agent.namespace}'?`)) return;
    await api.deleteAgent(agent.name, agent.namespace);
    onRefresh();
  }

  async function openLogs(podName: string, podNamespace?: string) {
    setLogPod(podName);
    setLogText("Loading pod logs...");
    try {
      const txt = await api.getPodLogs(podName, 300, podNamespace);
      setLogText(txt || "(no log output yet)");
    } catch (err) {
      setLogText(`Error fetching logs: ${err}`);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-lg font-semibold text-white">Pipecat Agents</h1>
          <p className="text-xs text-slate-400">
            Managed by <code className="text-slate-300">PipecatAgent</code> CRDs with pre-warmed
            pod pools and zero-downtime call draining.
          </p>
        </div>
        <button
          onClick={() => (showCreate ? setShowCreate(false) : openNewForm())}
          className="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-sky-500"
        >
          <Plus className="h-4 w-4" />
          Deploy Agent
        </button>
      </div>

      {showCreate && (
        <form
          onSubmit={handleDeploy}
          className="space-y-4 rounded-xl border border-slate-800 bg-slate-900 p-5"
        >
          <h2 className="text-sm font-semibold text-white">
            {editing ? `Edit Agent '${name}' (Zero-Downtime Rolling Update)` : "Deploy New PipecatAgent"}
          </h2>
          {error && (
            <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
              {error}
            </div>
          )}
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {activeNs === "*" && !editing && (
              <label className="block text-xs sm:col-span-2">
                <span className="text-slate-400">Target Organization / Namespace</span>
                <select
                  value={targetNs}
                  onChange={(e) => setTargetNs(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
                >
                  {organizations.map((org) => (
                    <option key={org.namespace} value={org.namespace}>
                      {org.label}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <label className="block text-xs">
              <span className="text-slate-400">Agent Name</span>
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={editing}
                required
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white disabled:opacity-60"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Container Image</span>
              <input
                value={image}
                onChange={(e) => setImage(e.target.value)}
                required
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Pre-warmed Pods (minAgents)</span>
              <input
                type="number"
                min={0}
                value={minAgents}
                onChange={(e) => setMinAgents(Number(e.target.value))}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Max Concurrency (maxAgents)</span>
              <input
                type="number"
                min={1}
                value={maxAgents}
                onChange={(e) => setMaxAgents(Number(e.target.value))}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Pod Reuse Policy</span>
              <select
                value={reusePolicy}
                onChange={(e) => setReusePolicy(e.target.value as "Never" | "Cooldown")}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              >
                <option value="Never">Never (Strict pod-per-session isolation)</option>
                <option value="Cooldown">Cooldown (Warm pod reuse for cooldownSeconds)</option>
              </select>
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Cooldown Seconds</span>
              <input
                type="number"
                min={0}
                value={cooldownSeconds}
                onChange={(e) => setCooldownSeconds(Number(e.target.value))}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Compute Profile</span>
              <select
                value={profile}
                onChange={(e) => setProfile(e.target.value)}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              >
                <option value="agent-1x">agent-1x (0.5 vCPU / 1Gi)</option>
                <option value="agent-2x">agent-2x (1.0 vCPU / 2Gi)</option>
                <option value="agent-3x">agent-3x (1.5 vCPU / 3Gi)</option>
                <option value="agent-gpu-small">agent-gpu-small (2 vCPU / 8Gi / 1 GPU)</option>
              </select>
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Default Transport</span>
              <select
                value={transport}
                onChange={(e) => setTransport(e.target.value as typeof transport)}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              >
                <option value="livekit">LiveKit WebRTC (Default)</option>
                <option value="websocket">WebSocket / Telephony</option>
                <option value="daily">Daily WebRTC</option>
                <option value="smallwebrtc">SmallWebRTC</option>
              </select>
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Secret Sets (comma-separated K8s Secrets)</span>
              <input
                value={secretRefs}
                onChange={(e) => setSecretRefs(e.target.value)}
                placeholder="e.g. ai-provider-secrets"
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Image Pull Secrets (comma-separated)</span>
              <input
                value={imagePullSecrets}
                onChange={(e) => setImagePullSecrets(e.target.value)}
                placeholder="e.g. corp-regcred"
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs sm:col-span-2">
              <span className="text-slate-400">Environment Variables (KEY=VALUE, one per line)</span>
              <textarea
                rows={3}
                value={envText}
                onChange={(e) => setEnvText(e.target.value)}
                placeholder={"OPENAI_MODEL=gpt-4o-mini\nOPENAI_BASE_URL=http://vllm.ai-models.svc:8000/v1"}
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
              />
            </label>
          </div>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setShowCreate(false)}
              className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={busy}
              className="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
            >
              {busy ? "Deploying..." : "Apply CRD"}
            </button>
          </div>
        </form>
      )}

      <div className="space-y-4">
        {agents.map((agent) => {
          const agentPods = pods.filter(
            (p) => p.agentName === agent.name && p.namespace === agent.namespace
          );
          return (
            <div
              key={`${agent.namespace}/${agent.name}`}
              className="rounded-xl border border-slate-800 bg-slate-900/70 p-5"
            >
              <div className="flex flex-wrap items-center justify-between gap-4">
                <div>
                  <div className="flex flex-wrap items-center gap-2.5">
                    <h3 className="text-base font-semibold text-white">{agent.name}</h3>
                    {activeNs === "*" && (
                      <span className="rounded bg-amber-500/15 px-2 py-0.5 font-mono text-[11px] text-amber-300">
                        ns:{agent.namespace}
                      </span>
                    )}
                    <StatusBadge status={agent.phase} />
                    <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-300">
                      rev:{agent.revision}
                    </span>
                    <span className="rounded bg-indigo-500/15 px-2 py-0.5 text-[11px] font-medium text-indigo-300">
                      {agent.spec.transports.default}
                    </span>
                  </div>
                  <p className="mt-1 font-mono text-xs text-slate-400">
                    {agent.spec.image} • {agent.spec.agentProfile}
                  </p>
                </div>

                <div className="flex items-center gap-3">
                  <div className="flex items-center gap-1.5 rounded-lg border border-slate-800 bg-slate-950 px-2.5 py-1 text-xs">
                    <span className="text-slate-400">Warm Target:</span>
                    <button
                      onClick={() => handleScale(agent, -1)}
                      className="rounded bg-slate-800 px-1.5 text-slate-200 hover:bg-slate-700"
                    >
                      -
                    </button>
                    <span className="w-6 text-center font-mono font-semibold text-white">
                      {agent.spec.scaling.minAgents}
                    </span>
                    <button
                      onClick={() => handleScale(agent, 1)}
                      className="rounded bg-slate-800 px-1.5 text-slate-200 hover:bg-slate-700"
                    >
                      +
                    </button>
                    <span className="text-slate-500">/ max {agent.spec.scaling.maxAgents}</span>
                  </div>
                  <button
                    onClick={() => openEditForm(agent)}
                    className="rounded-lg border border-slate-700 p-2 text-slate-300 hover:border-sky-500/50 hover:text-sky-300"
                    title="Edit agent spec / rolling update"
                  >
                    <Pencil className="h-4 w-4" />
                  </button>
                  <button
                    onClick={() => handleDelete(agent)}
                    className="rounded-lg border border-rose-500/30 p-2 text-rose-400 hover:bg-rose-500/10"
                    title="Delete agent"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </div>
              </div>

              <div className="mt-4 grid grid-cols-4 gap-2 text-center text-xs">
                <div className="rounded-lg bg-slate-950/60 p-2">
                  <div className="text-emerald-400 font-semibold">{agent.counts.warm}</div>
                  <div className="text-[11px] text-slate-500">Warm</div>
                </div>
                <div className="rounded-lg bg-slate-950/60 p-2">
                  <div className="text-sky-400 font-semibold">{agent.counts.active}</div>
                  <div className="text-[11px] text-slate-500">Active</div>
                </div>
                <div className="rounded-lg bg-slate-950/60 p-2">
                  <div className="text-amber-400 font-semibold">{agent.counts.draining}</div>
                  <div className="text-[11px] text-slate-500">Draining</div>
                </div>
                <div className="rounded-lg bg-slate-950/60 p-2">
                  <div className="text-purple-400 font-semibold">{agent.counts.pending}</div>
                  <div className="text-[11px] text-slate-500">Pending</div>
                </div>
              </div>

              {agentPods.length > 0 && (
                <div className="mt-4 border-t border-slate-800 pt-3">
                  <div className="mb-2 text-[11px] font-medium uppercase tracking-wider text-slate-500">
                    Pod Instances
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {agentPods.map((p) => (
                      <button
                        key={p.name}
                        onClick={() => openLogs(p.name, p.namespace)}
                        className="inline-flex items-center gap-2 rounded-lg border border-slate-800 bg-slate-950 px-2.5 py-1.5 text-xs hover:border-slate-700"
                      >
                        <Terminal className="h-3.5 w-3.5 text-slate-400" />
                        <span className="font-mono text-slate-200">{p.name}</span>
                        <StatusBadge status={p.state} />
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>
          );
        })}
      </div>

      {logPod && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="flex max-h-[80vh] w-full max-w-3xl flex-col rounded-xl border border-slate-700 bg-slate-950">
            <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
              <span className="font-mono text-xs font-semibold text-white">Logs: {logPod}</span>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => openLogs(logPod)}
                  className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700"
                >
                  <RefreshCw className="h-3 w-3" /> Refresh
                </button>
                <button
                  onClick={() => setLogPod(null)}
                  className="rounded bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700"
                >
                  Close
                </button>
              </div>
            </div>
            <pre className="flex-1 overflow-auto p-4 font-mono text-xs leading-relaxed text-slate-300">
              {logText}
            </pre>
          </div>
        </div>
      )}
    </div>
  );
}
