import React, { useEffect, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  Code2,
  Container,
  Minus,
  Pencil,
  Plus,
  RefreshCw,
  Search,
  Terminal,
  Trash2,
  Upload
} from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type PodSummary,
  type SecretSetSummary,
  type TransportName
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import {
  ConfirmDialog,
  KeyValueEditor,
  ScopeGuardBanner,
  SecretMultiPicker,
  SegmentedPoolBar,
  SlideOverDrawer,
  type KeyValueRow,
  type OrgOption
} from "../components/ui";
import { BOT_TEMPLATES } from "./botTemplates";

interface Props {
  agents: AgentResponse[];
  pods: PodSummary[];
  secrets: SecretSetSummary[];
  organizations: OrgOption[];
  canOperate: boolean;
  defaultRunnerImage: string;
  initialOpenDeploy?: boolean;
  onConsumeOpenDeploy?: () => void;
  onSwitchOrg: (ns: string) => void;
  onNavigate: (tab: string) => void;
  onRefresh: () => void;
}

const TRANSPORTS: Array<{ value: TransportName; label: string }> = [
  { value: "livekit", label: "LiveKit" },
  { value: "smallwebrtc", label: "WebRTC (Generic)" },
  { value: "websocket", label: "WebSocket" },
  { value: "daily", label: "Daily" },
  { value: "sip", label: "SIP" },
  { value: "moq", label: "MOQ" }
];

const FREE_STUN_PRESETS: Array<{ label: string; servers: Array<{ urls: string[] }> }> = [
  {
    label: "Google + Cloudflare STUN (Free)",
    servers: [
      { urls: ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"] }
    ]
  },
  {
    label: "Google STUN",
    servers: [{ urls: ["stun:stun.l.google.com:19302", "stun:stun1.l.google.com:19302"] }]
  },
  {
    label: "Cloudflare STUN",
    servers: [{ urls: ["stun:stun.cloudflare.com:3478"] }]
  }
];

const ALL_TELEPHONY_PROVIDERS: Array<{ id: string; label: string }> = [
  { id: "twilio", label: "Twilio" },
  { id: "telnyx", label: "Telnyx" },
  { id: "plivo", label: "Plivo" },
  { id: "exotel", label: "Exotel" },
  { id: "vonage", label: "Vonage" },
  { id: "jambonz", label: "Jambonz" },
  { id: "genesys", label: "Genesys" }
];

export function Agents({
  agents,
  pods,
  secrets,
  organizations,
  canOperate,
  defaultRunnerImage,
  initialOpenDeploy,
  onConsumeOpenDeploy,
  onSwitchOrg,
  onNavigate,
  onRefresh
}: Props) {
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [query, setQuery] = useState("");
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [hadCodeBefore, setHadCodeBefore] = useState(false);
  const [deployMode, setDeployMode] = useState<"code" | "image">("code");
  const [botCode, setBotCode] = useState(BOT_TEMPLATES[0].code);
  const [codeLoading, setCodeLoading] = useState(false);
  const [targetNs, setTargetNs] = useState(activeNs);
  const [name, setName] = useState("my-voice-bot");
  const [image, setImage] = useState(defaultRunnerImage);
  const [minAgents, setMinAgents] = useState(1);
  const [maxAgents, setMaxAgents] = useState(5);
  const [reusePolicy, setReusePolicy] = useState<"Never" | "Cooldown">("Never");
  const [cooldownSeconds, setCooldownSeconds] = useState(300);
  const [profile, setProfile] = useState("agent-1x");
  const [transport, setTransport] = useState<TransportName>("livekit");
  const [showTransportConfig, setShowTransportConfig] = useState(false);
  const [lkEnabled, setLkEnabled] = useState(true);
  const [lkUrl, setLkUrl] = useState("");
  const [lkSecretRef, setLkSecretRef] = useState("");
  const [dailyEnabled, setDailyEnabled] = useState(false);
  const [dailyApiUrl, setDailyApiUrl] = useState("");
  const [dailySecretRef, setDailySecretRef] = useState("");
  const [telephonyProviders, setTelephonyProviders] = useState<string[]>(
    ALL_TELEPHONY_PROVIDERS.map((p) => p.id)
  );
  const [swEnabled, setSwEnabled] = useState(true);
  const [swIceProvider, setSwIceProvider] = useState("");
  const [swSecretRef, setSwSecretRef] = useState("");
  const [swIceCredentialsUrl, setSwIceCredentialsUrl] = useState("");
  const [swIceJson, setSwIceJson] = useState("");
  const [swInternalIceJson, setSwInternalIceJson] = useState("");
  const [sipEnabled, setSipEnabled] = useState(true);
  const [sipDomain, setSipDomain] = useState("");
  const [sipUser, setSipUser] = useState("");
  const [sipProto, setSipProto] = useState<"udp" | "tcp" | "tls">("udp");
  const [moqEnabled, setMoqEnabled] = useState(true);
  const [moqRelayUrl, setMoqRelayUrl] = useState("");
  const [moqInternalRelayUrl, setMoqInternalRelayUrl] = useState("");
  const [moqVerifySsl, setMoqVerifySsl] = useState(true);
  const [selectedSecrets, setSelectedSecrets] = useState<string[]>([]);
  const [selectedPullSecrets, setSelectedPullSecrets] = useState<string[]>([]);
  const [envRows, setEnvRows] = useState<KeyValueRow[]>([]);
  const [clusterSecrets, setClusterSecrets] = useState<SecretSetSummary[]>([]);
  const [secretsLoading, setSecretsLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [deleteTarget, setDeleteTarget] = useState<AgentResponse | null>(null);
  const [logTarget, setLogTarget] = useState<{ name: string; namespace: string } | null>(null);
  const [logText, setLogText] = useState("");

  async function fetchClusterSecrets(ns: string) {
    if (!canOperate || !ns || ns === "*") {
      setClusterSecrets([]);
      return;
    }
    setSecretsLoading(true);
    try {
      const items = await api.listSecrets(ns, true);
      setClusterSecrets(items);
    } catch {
      setClusterSecrets(secrets.filter((s) => s.namespace === ns));
    } finally {
      setSecretsLoading(false);
    }
  }

  function openNewDrawer() {
    if (isAllOrgs || !canOperate) return;
    setEditing(false);
    setHadCodeBefore(false);
    setDeployMode("code");
    setBotCode(BOT_TEMPLATES[1].code);
    setCodeLoading(false);
    setTargetNs(activeNs);
    setName("my-voice-bot");
    setImage(defaultRunnerImage);
    setMinAgents(1);
    setMaxAgents(5);
    setReusePolicy("Never");
    setCooldownSeconds(300);
    setProfile("agent-1x");
    setTransport("livekit");
    setShowTransportConfig(false);
    setLkEnabled(true);
    setLkUrl("");
    setLkSecretRef("");
    setDailyEnabled(false);
    setDailyApiUrl("");
    setDailySecretRef("");
    setTelephonyProviders(ALL_TELEPHONY_PROVIDERS.map((p) => p.id));
    setSwEnabled(true);
    setSwIceProvider("");
    setSwSecretRef("");
    setSwIceCredentialsUrl("");
    setSwIceJson("");
    setSwInternalIceJson("");
    setSipEnabled(true);
    setSipDomain("");
    setSipUser("");
    setSipProto("udp");
    setMoqEnabled(true);
    setMoqRelayUrl("");
    setMoqInternalRelayUrl("");
    setMoqVerifySsl(true);
    setSelectedSecrets([]);
    setSelectedPullSecrets([]);
    setEnvRows([]);
    setError(null);
    setDrawerOpen(true);
    void fetchClusterSecrets(activeNs);
  }

  useEffect(() => {
    if (initialOpenDeploy && !isAllOrgs && canOperate) {
      openNewDrawer();
      onConsumeOpenDeploy?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialOpenDeploy, isAllOrgs, canOperate]);

  function openEditDrawer(agent: AgentResponse) {
    if (!canOperate) return;
    const isCodeAgent = Boolean(agent.spec.codeConfigMap);
    setEditing(true);
    setHadCodeBefore(isCodeAgent);
    setDeployMode(isCodeAgent ? "code" : "image");
    setTargetNs(agent.namespace);
    setName(agent.name);
    setImage(agent.spec.image);
    setMinAgents(agent.spec.scaling.minAgents);
    setMaxAgents(agent.spec.scaling.maxAgents);
    setReusePolicy(agent.spec.scaling.reusePolicy);
    setCooldownSeconds(agent.spec.scaling.cooldownSeconds);
    setProfile(agent.spec.agentProfile);
    const tr = agent.spec.transports;
    setTransport(tr.default);
    setLkEnabled(tr.livekit?.enabled ?? true);
    setLkUrl(tr.livekit?.url || "");
    setLkSecretRef(tr.livekit?.secretRef || "");
    setDailyEnabled(Boolean(tr.daily?.enabled));
    setDailyApiUrl(tr.daily?.apiUrl || "");
    setDailySecretRef(tr.daily?.secretRef || "");
    setTelephonyProviders(
      tr.websocket?.telephonyProviders ?? ALL_TELEPHONY_PROVIDERS.map((p) => p.id)
    );
    setSwEnabled(tr.smallwebrtc?.enabled ?? true);
    setSwIceProvider(tr.smallwebrtc?.iceProvider || "");
    setSwSecretRef(tr.smallwebrtc?.secretRef || "");
    setSwIceCredentialsUrl(tr.smallwebrtc?.iceCredentialsUrl || "");
    setSwIceJson(
      tr.smallwebrtc?.iceServers && tr.smallwebrtc.iceServers.length > 0
        ? JSON.stringify(tr.smallwebrtc.iceServers, null, 2)
        : ""
    );
    setSwInternalIceJson(
      tr.smallwebrtc?.internalIceServers && tr.smallwebrtc.internalIceServers.length > 0
        ? JSON.stringify(tr.smallwebrtc.internalIceServers, null, 2)
        : ""
    );
    setSipEnabled(tr.sip?.enabled ?? true);
    setSipDomain(tr.sip?.domain || "");
    setSipUser(tr.sip?.user || "");
    const sp = (tr.sip?.transport || "udp").toLowerCase();
    setSipProto(sp === "tcp" || sp === "tls" ? sp : "udp");
    setMoqEnabled(tr.moq?.enabled ?? true);
    setMoqRelayUrl(tr.moq?.relayUrl || "");
    setMoqInternalRelayUrl(tr.moq?.internalRelayUrl || "");
    setMoqVerifySsl(tr.moq?.verifySsl ?? true);
    setShowTransportConfig(
      Boolean(
        tr.livekit?.url ||
          tr.livekit?.secretRef ||
          tr.sip?.domain ||
          tr.moq?.relayUrl ||
          tr.daily?.enabled ||
          tr.smallwebrtc?.secretRef ||
          tr.smallwebrtc?.iceCredentialsUrl ||
          tr.smallwebrtc?.iceProvider ||
          (tr.smallwebrtc?.iceServers && tr.smallwebrtc.iceServers.length > 0)
      )
    );
    setSelectedSecrets(agent.spec.secretRefs || []);
    setSelectedPullSecrets(agent.spec.imagePullSecrets || []);
    setEnvRows((agent.spec.env || []).map((e) => ({ key: e.name, value: e.value })));
    setError(null);
    setDrawerOpen(true);
    void fetchClusterSecrets(agent.namespace);

    if (isCodeAgent) {
      setCodeLoading(true);
      setBotCode("# Loading bot.py from Kubernetes ConfigMap...");
      api
        .getAgentCode(agent.name, agent.namespace)
        .then((res) => setBotCode(res.code))
        .catch((err) => setError(`Failed to load bot.py: ${String(err)}`))
        .finally(() => setCodeLoading(false));
    } else {
      setBotCode(BOT_TEMPLATES[0].code);
      setCodeLoading(false);
    }
  }

  function handleUploadPyFile(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        setBotCode(reader.result);
        setError(null);
      }
    };
    reader.readAsText(file);
    e.target.value = "";
  }

  async function handleDeploy(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const parsedEnv = envRows
        .map((r) => ({ name: r.key.trim(), value: r.value }))
        .filter((r) => r.name.length > 0);
      let parsedIceServers: Array<Record<string, unknown>> = [];
      let parsedInternalIceServers: Array<Record<string, unknown>> = [];
      if (swIceJson.trim()) {
        const parsed = JSON.parse(swIceJson);
        if (!Array.isArray(parsed)) {
          throw new Error("SmallWebRTC Client ICE Servers must be a JSON array.");
        }
        parsedIceServers = parsed as Array<Record<string, unknown>>;
      }
      if (swInternalIceJson.trim()) {
        const parsed = JSON.parse(swInternalIceJson);
        if (!Array.isArray(parsed)) {
          throw new Error("SmallWebRTC Pod Internal ICE Servers must be a JSON array.");
        }
        parsedInternalIceServers = parsed as Array<Record<string, unknown>>;
      }

      const resolvedImage =
        deployMode === "code" ? image.trim() || defaultRunnerImage : image.trim();
      await api.upsertAgent(
        name.trim(),
        {
          image: resolvedImage,
          agentProfile: profile,
          scaling: {
            minAgents,
            maxAgents: Math.max(maxAgents, minAgents),
            cooldownSeconds,
            reusePolicy,
            coldStartTimeoutSeconds: 60
          },
          transports: {
            default: transport,
            livekit: {
              enabled: lkEnabled || transport === "livekit",
              url: lkUrl.trim() || null,
              secretRef: lkSecretRef || null
            },
            daily: {
              enabled: dailyEnabled || transport === "daily",
              apiUrl: dailyApiUrl.trim() || null,
              secretRef: dailySecretRef || null
            },
            websocket: { enabled: true, telephonyProviders },
            smallwebrtc: {
              enabled: swEnabled || transport === "smallwebrtc",
              iceServers: parsedIceServers,
              internalIceServers: parsedInternalIceServers,
              secretRef: swSecretRef || null,
              iceCredentialsUrl: swIceCredentialsUrl.trim() || null,
              iceProvider: swIceProvider || null
            },
            sip: {
              enabled: sipEnabled || transport === "sip",
              domain: sipDomain.trim() || null,
              user: sipUser.trim() || null,
              transport: sipProto
            },
            moq: {
              enabled: moqEnabled || transport === "moq",
              relayUrl: moqRelayUrl.trim() || null,
              internalRelayUrl: moqInternalRelayUrl.trim() || null,
              verifySsl: moqVerifySsl
            }
          },
          secretRefs: selectedSecrets,
          imagePullSecrets: selectedPullSecrets,
          env: parsedEnv
        },
        targetNs,
        deployMode === "code"
          ? { botCode }
          : hadCodeBefore
            ? { clearBotCode: true }
            : undefined
      );
      setDrawerOpen(false);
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

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteAgent(deleteTarget.name, deleteTarget.namespace);
      setDeleteTarget(null);
      onRefresh();
    } finally {
      setBusy(false);
    }
  }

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

  const effectiveSecrets =
    clusterSecrets.length > 0 ? clusterSecrets : secrets.filter((s) => s.namespace === targetNs);
  const orgSecrets = effectiveSecrets.filter((s) => s.type !== "kubernetes.io/dockerconfigjson");
  const orgPullSecrets = effectiveSecrets.filter(
    (s) => s.type === "kubernetes.io/dockerconfigjson"
  );
  const knownImages = Array.from(
    new Set(["pipecat-k8s/example-livekit-agent:dev", ...agents.map((a) => a.spec.image)])
  );
  const filteredAgents = agents.filter((a) => {
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      a.name.toLowerCase().includes(q) ||
      a.namespace.toLowerCase().includes(q) ||
      a.spec.image.toLowerCase().includes(q)
    );
  });

  return (
    <div className="space-y-5">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to deploy new agents. You can still inspect, scale, or update existing agents below."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Agents &amp; Pools</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Pre-warmed <code className="rounded bg-slate-100 px-1 py-0.5">PipecatAgent</code>{" "}
            workloads with zero-downtime call draining.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-4">
          <div className="hidden items-center gap-3 text-xs text-slate-600 sm:flex">
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-xs bg-emerald-500" /> Warm
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-xs bg-indigo-600" /> Active
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2.5 w-2.5 rounded-xs bg-amber-500" /> Draining
            </span>
          </div>
          {canOperate && (
            <button
              onClick={openNewDrawer}
              disabled={isAllOrgs}
              title={isAllOrgs ? "Select a specific organization to deploy an agent" : undefined}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Plus className="h-4 w-4" /> Deploy Agent
            </button>
          )}
        </div>
      </div>

      {/* Search bar */}
      <div className="relative max-w-sm">
        <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Filter agents by name, namespace, or image..."
          className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
        />
      </div>

      {/* High-density Agents Table */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
              <tr>
                <th className="px-4 py-3">Agent</th>
                <th className="px-4 py-3">Namespace</th>
                <th className="px-4 py-3">Revision</th>
                <th className="px-4 py-3">Transport</th>
                <th className="px-4 py-3">Pool Capacity</th>
                <th className="px-4 py-3">Warm Target</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/80">
              {filteredAgents.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-6 py-12 text-center text-slate-500">
                    {agents.length === 0
                      ? "No agents deployed in this scope yet. Click Deploy Agent to launch your first voice bot."
                      : "No agents match your search filter."}
                  </td>
                </tr>
              ) : (
                filteredAgents.map((agent) => {
                  const rowKey = `${agent.namespace}/${agent.name}`;
                  const isExpanded = expandedKey === rowKey;
                  const agentPods = pods.filter(
                    (p) => p.agentName === agent.name && p.namespace === agent.namespace
                  );
                  return (
                    <React.Fragment key={rowKey}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="px-4 py-3.5">
                          <div className="flex items-start gap-2">
                            <button
                              type="button"
                              onClick={() => setExpandedKey(isExpanded ? null : rowKey)}
                              className="mt-0.5 rounded p-0.5 text-slate-400 hover:bg-slate-200/60 hover:text-slate-700"
                              title="Toggle pod instances"
                            >
                              {isExpanded ? (
                                <ChevronDown className="h-3.5 w-3.5" />
                              ) : (
                                <ChevronRight className="h-3.5 w-3.5" />
                              )}
                            </button>
                            <div className="min-w-0">
                              <div className="flex items-center gap-1.5 font-semibold text-slate-900">
                                <span>{agent.name}</span>
                                {agent.spec.codeConfigMap && (
                                  <span
                                    title={`Mounted from ConfigMap ${agent.spec.codeConfigMap}`}
                                    className="inline-flex items-center gap-0.5 rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-700"
                                  >
                                    <Code2 className="h-2.5 w-2.5" /> bot.py
                                  </span>
                                )}
                              </div>
                              <div className="max-w-[220px] truncate font-mono text-[11px] text-slate-500">
                                {agent.spec.image} · {agent.spec.agentProfile}
                              </div>
                            </div>
                          </div>
                        </td>
                        <td className="px-4 py-3.5">
                          <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                            {agent.namespace}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                            rev-{agent.revision.slice(0, 7)}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                            {agent.spec.transports.default}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <SegmentedPoolBar
                            warm={agent.counts.warm}
                            active={agent.counts.active}
                            draining={agent.counts.draining}
                            pending={agent.counts.pending}
                            max={agent.spec.scaling.maxAgents}
                          />
                        </td>
                        <td className="px-4 py-3.5">
                          <div className="inline-flex items-center gap-2">
                            {canOperate ? (
                              <div className="inline-flex items-center rounded-lg border border-slate-200 bg-white">
                                <button
                                  type="button"
                                  onClick={() => handleScale(agent, -1)}
                                  disabled={agent.spec.scaling.minAgents <= 0}
                                  className="px-2 py-1 text-slate-600 hover:bg-slate-50 disabled:opacity-30"
                                  aria-label="Decrease warm target"
                                >
                                  <Minus className="h-3 w-3" />
                                </button>
                                <span className="min-w-[26px] border-x border-slate-200 px-2 py-0.5 text-center font-mono text-xs font-semibold text-slate-900 tabular-nums">
                                  {agent.spec.scaling.minAgents}
                                </span>
                                <button
                                  type="button"
                                  onClick={() => handleScale(agent, 1)}
                                  disabled={agent.spec.scaling.minAgents >= agent.spec.scaling.maxAgents}
                                  className="px-2 py-1 text-slate-600 hover:bg-slate-50 disabled:opacity-30"
                                  aria-label="Increase warm target"
                                >
                                  <Plus className="h-3 w-3" />
                                </button>
                              </div>
                            ) : (
                              <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-700 tabular-nums">
                                {agent.spec.scaling.minAgents}
                              </span>
                            )}
                            <span className="text-[11px] text-slate-400 tabular-nums">
                              max {agent.spec.scaling.maxAgents}
                            </span>
                          </div>
                        </td>
                        <td className="px-4 py-3.5">
                          <StatusBadge status={agent.phase} />
                        </td>
                        <td className="px-4 py-3.5 text-right">
                          {canOperate ? (
                            <div className="inline-flex items-center gap-1">
                              <button
                                type="button"
                                onClick={() => openEditDrawer(agent)}
                                className="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-600 hover:border-indigo-300 hover:text-indigo-600"
                                title="Edit agent / rolling update"
                              >
                                <Pencil className="h-3.5 w-3.5" />
                              </button>
                              <button
                                type="button"
                                onClick={() => setDeleteTarget(agent)}
                                className="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-500 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                                title="Delete agent"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            </div>
                          ) : (
                            <span className="text-[11px] text-slate-400">Read-only</span>
                          )}
                        </td>
                      </tr>

                      {isExpanded && (
                        <tr className="bg-slate-50/70">
                          <td colSpan={8} className="px-6 py-4">
                            <div className="mb-2 flex items-center justify-between text-[11px] font-semibold text-slate-500 uppercase">
                              <span>
                                Pod Instances ({agentPods.length}) · Reuse Policy:{" "}
                                {agent.spec.scaling.reusePolicy}
                              </span>
                              {canOperate && agent.spec.secretRefs.length > 0 && (
                                <span className="font-mono font-normal normal-case text-slate-500">
                                  Secrets: {agent.spec.secretRefs.join(", ")}
                                </span>
                              )}
                            </div>
                            {agentPods.length === 0 ? (
                              <div className="text-xs text-slate-500">
                                No pods currently running for this agent.
                              </div>
                            ) : (
                              <div className="flex flex-wrap gap-2">
                                {agentPods.map((p) => (
                                  <button
                                    key={p.name}
                                    type="button"
                                    onClick={() => openLogs(p.name, p.namespace)}
                                    className="inline-flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs shadow-2xs transition hover:border-indigo-300"
                                  >
                                    <Terminal className="h-3.5 w-3.5 text-slate-400" />
                                    <span className="font-mono font-medium text-slate-800">
                                      {p.name}
                                    </span>
                                    <StatusBadge status={p.state} />
                                  </button>
                                ))}
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Deploy / Edit Agent Slide-Over Drawer */}
      <SlideOverDrawer
        open={drawerOpen}
        title={editing ? `Edit Agent · ${name}` : "Deploy New Agent"}
        subtitle={`Namespace: ${targetNs}${editing ? " · Zero-downtime rolling update" : ""}`}
        onClose={() => setDrawerOpen(false)}
        footer={
          <>
            <button
              type="button"
              onClick={() => setDrawerOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="deploy-agent-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Deploying..." : editing ? "Save & Roll Out" : "Deploy Agent"}
            </button>
          </>
        }
      >
        <form id="deploy-agent-form" onSubmit={handleDeploy} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Agent Name</span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={editing}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none disabled:bg-slate-100 disabled:text-slate-500"
            />
          </label>

          {/* Deploy Source Mode: Direct Python bot.py vs Custom Container Image */}
          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Deployment Source</span>
            <div className="grid grid-cols-2 rounded-lg border border-slate-200 bg-slate-50 p-1">
              <button
                type="button"
                onClick={() => {
                  setDeployMode("code");
                  if (!image.trim() || image === "pipecat-k8s/example-livekit-agent:dev") {
                    setImage(defaultRunnerImage);
                  }
                }}
                className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-semibold transition ${
                  deployMode === "code"
                    ? "bg-indigo-600 text-white shadow-2xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                <Code2 className="h-3.5 w-3.5" /> Python Code (bot.py)
              </button>
              <button
                type="button"
                onClick={() => setDeployMode("image")}
                className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs font-semibold transition ${
                  deployMode === "image"
                    ? "bg-indigo-600 text-white shadow-2xs"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                <Container className="h-3.5 w-3.5" /> Custom Image
              </button>
            </div>
          </div>

          {deployMode === "code" && (
            <div className="space-y-2 rounded-xl border border-indigo-200/80 bg-indigo-50/30 p-3 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-semibold text-slate-800">
                  bot.py Source{" "}
                  <span className="font-normal text-slate-500">
                    (mounted read-only via ConfigMap)
                  </span>
                </span>
                <div className="flex items-center gap-2">
                  <select
                    value=""
                    onChange={(e) => {
                      const tpl = BOT_TEMPLATES.find((t) => t.id === e.target.value);
                      if (tpl) setBotCode(tpl.code);
                    }}
                    className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 focus:border-indigo-500 focus:outline-none"
                  >
                    <option value="">Load template...</option>
                    {BOT_TEMPLATES.map((t) => (
                      <option key={t.id} value={t.id}>
                        {t.label}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    onClick={() => fileInputRef.current?.click()}
                    className="inline-flex items-center gap-1 rounded-md border border-indigo-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-indigo-700 hover:bg-indigo-50"
                  >
                    <Upload className="h-3 w-3" /> Upload .py
                  </button>
                  <input
                    ref={fileInputRef}
                    type="file"
                    accept=".py,.txt"
                    onChange={handleUploadPyFile}
                    className="hidden"
                  />
                </div>
              </div>
              <textarea
                rows={12}
                value={botCode}
                onChange={(e) => setBotCode(e.target.value)}
                disabled={codeLoading}
                required={deployMode === "code"}
                spellCheck={false}
                className="w-full rounded-lg border border-slate-300 bg-slate-950 p-3 font-mono text-[11px] leading-relaxed text-slate-100 focus:border-indigo-500 focus:outline-none disabled:opacity-60"
              />
              <div className="flex items-center justify-between text-[11px] text-slate-500">
                <span>Validated with Python AST before rollout · Auto-deleted with agent</span>
                <span className="font-mono tabular-nums">
                  {(new TextEncoder().encode(botCode).length / 1024).toFixed(1)} / 256 KB
                </span>
              </div>
            </div>
          )}

          <div className="space-y-1.5 text-xs">
            <label className="block">
              <span className="font-semibold text-slate-800">
                {deployMode === "code" ? "Base Runner Image" : "Container Image"}
              </span>
              <input
                list="known-agent-images"
                value={image}
                onChange={(e) => setImage(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
              />
              <datalist id="known-agent-images">
                {Array.from(new Set([defaultRunnerImage, ...knownImages])).map((img) => (
                  <option key={img} value={img} />
                ))}
              </datalist>
            </label>
            {deployMode === "image" && knownImages.length > 1 && (
              <div className="flex flex-wrap gap-1">
                {knownImages.slice(0, 4).map((img) => (
                  <button
                    key={img}
                    type="button"
                    onClick={() => setImage(img)}
                    className={`rounded-md border px-2 py-0.5 font-mono text-[10px] transition ${
                      image === img
                        ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                        : "border-slate-200 bg-slate-50 text-slate-600 hover:border-slate-300"
                    }`}
                  >
                    {img}
                  </button>
                ))}
              </div>
            )}
          </div>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Compute Profile</span>
            <select
              value={profile}
              onChange={(e) => setProfile(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            >
              <option value="agent-1x">agent-1x (0.5 vCPU / 1Gi)</option>
              <option value="agent-2x">agent-2x (1.0 vCPU / 2Gi)</option>
              <option value="agent-3x">agent-3x (1.5 vCPU / 3Gi)</option>
              <option value="agent-gpu-small">agent-gpu-small (2 vCPU / 8Gi / 1 GPU)</option>
            </select>
          </label>

          <div className="space-y-3 text-xs">
            <div className="flex items-center justify-between">
              <div className="font-semibold text-slate-800">Default Transport</div>
              <button
                type="button"
                onClick={() => setShowTransportConfig((v) => !v)}
                className="inline-flex items-center gap-1 text-[11px] font-medium text-indigo-600 hover:text-indigo-800"
              >
                {showTransportConfig ? (
                  <ChevronDown className="h-3.5 w-3.5" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5" />
                )}
                {showTransportConfig ? "Hide transport settings" : "Configure transports"}
              </button>
            </div>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {TRANSPORTS.map((t) => {
                const active = transport === t.value;
                return (
                  <button
                    key={t.value}
                    type="button"
                    onClick={() => {
                      setTransport(t.value);
                      if (t.value !== "livekit") setShowTransportConfig(true);
                    }}
                    className={`flex items-center justify-center gap-1.5 rounded-lg border px-2.5 py-2 text-xs font-medium transition ${
                      active
                        ? "border-indigo-600 bg-indigo-50/50 text-indigo-700 ring-1 ring-indigo-600"
                        : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                    }`}
                  >
                    {t.label}
                  </button>
                );
              })}
            </div>

            {showTransportConfig && (
              <div className="space-y-3.5 rounded-xl border border-slate-200 bg-slate-50/80 p-3.5">
                {/* Telephony Media Streams Providers */}
                <div>
                  <div className="font-semibold text-slate-700">
                    Telephony Media Streams Carriers ({telephonyProviders.length}/7)
                  </div>
                  <p className="mt-0.5 text-[11px] text-slate-500">
                    Allowed inbound providers for <code className="font-mono">/ws/&#123;provider&#125;</code> and carrier webhooks.
                  </p>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {ALL_TELEPHONY_PROVIDERS.map((p) => {
                      const active = telephonyProviders.includes(p.id);
                      return (
                        <button
                          key={p.id}
                          type="button"
                          onClick={() =>
                            setTelephonyProviders((prev) =>
                              prev.includes(p.id)
                                ? prev.filter((x) => x !== p.id)
                                : [...prev, p.id]
                            )
                          }
                          className={`rounded-md border px-2 py-1 text-[11px] font-medium transition ${
                            active
                              ? "border-indigo-600 bg-indigo-50 text-indigo-700"
                              : "border-slate-200 bg-white text-slate-500 hover:bg-slate-100"
                          }`}
                        >
                          {p.label}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {/* SIP Direct */}
                <div className="space-y-2 border-t border-slate-200/80 pt-3">
                  <label className="flex cursor-pointer items-center justify-between">
                    <span className="font-semibold text-slate-700">SIP Direct (baresip)</span>
                    <input
                      type="checkbox"
                      checked={sipEnabled}
                      onChange={(e) => setSipEnabled(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                  </label>
                  {sipEnabled && (
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                      <input
                        value={sipDomain}
                        onChange={(e) => setSipDomain(e.target.value)}
                        placeholder="Domain (sip.example.com:5060)"
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none sm:col-span-2"
                      />
                      <select
                        value={sipProto}
                        onChange={(e) => setSipProto(e.target.value as "udp" | "tcp" | "tls")}
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      >
                        <option value="udp">UDP</option>
                        <option value="tcp">TCP</option>
                        <option value="tls">TLS</option>
                      </select>
                      <input
                        value={sipUser}
                        onChange={(e) => setSipUser(e.target.value)}
                        placeholder="Default SIP user (e.g. pipecat)"
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none sm:col-span-3"
                      />
                    </div>
                  )}
                </div>

                {/* MOQ (Media over QUIC) */}
                <div className="space-y-2 border-t border-slate-200/80 pt-3">
                  <label className="flex cursor-pointer items-center justify-between">
                    <span className="font-semibold text-slate-700">MOQ (Media over QUIC)</span>
                    <input
                      type="checkbox"
                      checked={moqEnabled}
                      onChange={(e) => setMoqEnabled(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                  </label>
                  {moqEnabled && (
                    <div className="space-y-2">
                      <input
                        value={moqRelayUrl}
                        onChange={(e) => setMoqRelayUrl(e.target.value)}
                        placeholder="Client Relay URL (e.g. https://relay.example.com/moq)"
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                      <input
                        value={moqInternalRelayUrl}
                        onChange={(e) => setMoqInternalRelayUrl(e.target.value)}
                        placeholder="Pod Internal Relay URL (optional, defaults to Client URL)"
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                      <label className="flex cursor-pointer items-center gap-2 text-[11px] text-slate-600">
                        <input
                          type="checkbox"
                          checked={moqVerifySsl}
                          onChange={(e) => setMoqVerifySsl(e.target.checked)}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Verify TLS certificate on MOQ relay
                      </label>
                    </div>
                  )}
                </div>

                {/* Generic WebRTC (SmallWebRTC / WHIP / Free STUN & TURN) */}
                <div className="space-y-2 border-t border-slate-200/80 pt-3">
                  <label className="flex cursor-pointer items-center justify-between">
                    <div>
                      <span className="font-semibold text-slate-700">
                        Generic WebRTC (SmallWebRTC / WHIP)
                      </span>
                      <p className="text-[11px] text-slate-500">
                        Direct P2P WebRTC &amp; RFC 9725 WHIP with free STUN, Metered.ca, Cloudflare TURN, Xirsys, or Coturn.
                      </p>
                    </div>
                    <input
                      type="checkbox"
                      checked={swEnabled}
                      onChange={(e) => setSwEnabled(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                  </label>
                  {swEnabled && (
                    <div className="space-y-2">
                      <div className="flex flex-wrap gap-1.5">
                        {FREE_STUN_PRESETS.map((preset) => (
                          <button
                            key={preset.label}
                            type="button"
                            onClick={() =>
                              setSwIceJson(JSON.stringify(preset.servers, null, 2))
                            }
                            className="rounded-md border border-slate-200 bg-white px-2 py-1 text-[10px] font-medium text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                          >
                            + {preset.label}
                          </button>
                        ))}
                      </div>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <select
                          value={swIceProvider}
                          onChange={(e) => setSwIceProvider(e.target.value)}
                          className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                        >
                          <option value="">ICE Provider: Auto-detect from Secret / Static</option>
                          <option value="static">Static STUN / TURN</option>
                          <option value="metered">Metered.ca Open Relay (Free TURN)</option>
                          <option value="cloudflare">Cloudflare Realtime TURN (Free Tier)</option>
                          <option value="xirsys">Xirsys WebRTC ICE</option>
                          <option value="twilio">Twilio NTS (STUN/TURN)</option>
                          <option value="custom_url">Custom HTTPS ICE Credentials URL</option>
                        </select>
                        <select
                          value={swSecretRef}
                          onChange={(e) => setSwSecretRef(e.target.value)}
                          className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                        >
                          <option value="">ICE Credentials Secret (optional)</option>
                          {orgSecrets.map((s) => (
                            <option key={s.name} value={s.name}>
                              {s.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      <input
                        value={swIceCredentialsUrl}
                        onChange={(e) => setSwIceCredentialsUrl(e.target.value)}
                        placeholder="Optional Dynamic ICE JSON URL (e.g. https://app.metered.live/api/v1/turn/credentials?...)"
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                      <textarea
                        rows={2}
                        value={swIceJson}
                        onChange={(e) => setSwIceJson(e.target.value)}
                        placeholder='Optional Client ICE/TURN JSON array, e.g. [{"urls":["stun:stun.cloudflare.com:3478"]}]'
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                      <textarea
                        rows={2}
                        value={swInternalIceJson}
                        onChange={(e) => setSwInternalIceJson(e.target.value)}
                        placeholder="Optional Pod Internal ICE/TURN JSON array (for NAT / kind split-horizon TURN)"
                        className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                    </div>
                  )}
                </div>

                {/* LiveKit SFU (In-Cluster or External / LiveKit Cloud) */}
                <div className="space-y-2 border-t border-slate-200/80 pt-3">
                  <label className="flex cursor-pointer items-center justify-between">
                    <div>
                      <span className="font-semibold text-slate-700">
                        LiveKit WebRTC SFU
                      </span>
                      <p className="text-[11px] text-slate-500">
                        Uses in-cluster LiveKit by default; optionally override with LiveKit Cloud or an external SFU.
                      </p>
                    </div>
                    <input
                      type="checkbox"
                      checked={lkEnabled}
                      onChange={(e) => setLkEnabled(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                  </label>
                  {lkEnabled && (
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <input
                        value={lkUrl}
                        onChange={(e) => setLkUrl(e.target.value)}
                        placeholder="Optional External URL (wss://my-app.livekit.cloud)"
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                      <select
                        value={lkSecretRef}
                        onChange={(e) => setLkSecretRef(e.target.value)}
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      >
                        <option value="">External LiveKit Secret (optional)</option>
                        {orgSecrets.map((s) => (
                          <option key={s.name} value={s.name}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                    </div>
                  )}
                </div>

                {/* Daily WebRTC */}
                <div className="space-y-2 border-t border-slate-200/80 pt-3">
                  <label className="flex cursor-pointer items-center justify-between">
                    <div>
                      <span className="font-semibold text-slate-700">Daily WebRTC</span>
                      <p className="text-[11px] text-slate-500">
                        Allow <code className="font-mono">createDailyRoom=true</code> sessions (uses Gateway key or per-agent Secret).
                      </p>
                    </div>
                    <input
                      type="checkbox"
                      checked={dailyEnabled}
                      onChange={(e) => setDailyEnabled(e.target.checked)}
                      className="rounded border-slate-300 accent-indigo-600"
                    />
                  </label>
                  {dailyEnabled && (
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <select
                        value={dailySecretRef}
                        onChange={(e) => setDailySecretRef(e.target.value)}
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      >
                        <option value="">Daily Secret (default: Gateway key)</option>
                        {orgSecrets.map((s) => (
                          <option key={s.name} value={s.name}>
                            {s.name}
                          </option>
                        ))}
                      </select>
                      <input
                        value={dailyApiUrl}
                        onChange={(e) => setDailyApiUrl(e.target.value)}
                        placeholder="Optional Daily API URL (https://api.daily.co/v1)"
                        className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
                      />
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div className="text-xs">
              <div className="font-semibold text-slate-800">Min Agents (Warm)</div>
              <div className="mt-1.5 flex items-center rounded-lg border border-slate-300 bg-white">
                <button
                  type="button"
                  onClick={() => setMinAgents((v) => Math.max(0, v - 1))}
                  className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                >
                  <Minus className="h-3.5 w-3.5" />
                </button>
                <input
                  type="number"
                  min={0}
                  value={minAgents}
                  onChange={(e) => setMinAgents(Math.max(0, Number(e.target.value)))}
                  className="w-full border-x border-slate-200 py-1.5 text-center font-mono text-xs font-semibold text-slate-900 focus:outline-none"
                />
                <button
                  type="button"
                  onClick={() => setMinAgents((v) => v + 1)}
                  className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                >
                  <Plus className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>

            <div className="text-xs">
              <div className="font-semibold text-slate-800">Max Agents</div>
              <div className="mt-1.5 flex items-center rounded-lg border border-slate-300 bg-white">
                <button
                  type="button"
                  onClick={() => setMaxAgents((v) => Math.max(1, v - 1))}
                  className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                >
                  <Minus className="h-3.5 w-3.5" />
                </button>
                <input
                  type="number"
                  min={1}
                  value={maxAgents}
                  onChange={(e) => setMaxAgents(Math.max(1, Number(e.target.value)))}
                  className="w-full border-x border-slate-200 py-1.5 text-center font-mono text-xs font-semibold text-slate-900 focus:outline-none"
                />
                <button
                  type="button"
                  onClick={() => setMaxAgents((v) => v + 1)}
                  className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                >
                  <Plus className="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
          </div>

          <div className="text-xs">
            <div className="font-semibold text-slate-800">Reuse Policy</div>
            <div className="mt-1.5 grid grid-cols-2 gap-2.5">
              {(["Never", "Cooldown"] as const).map((p) => {
                const selected = reusePolicy === p;
                return (
                  <button
                    key={p}
                    type="button"
                    onClick={() => setReusePolicy(p)}
                    className={`rounded-lg border px-3 py-2 text-left transition ${
                      selected
                        ? "border-indigo-600 bg-indigo-50/40 ring-1 ring-indigo-600"
                        : "border-slate-200 bg-white hover:bg-slate-50"
                    }`}
                  >
                    <div className="font-semibold text-slate-900">{p}</div>
                    <div className="text-[11px] text-slate-500">
                      {p === "Never" ? "Fresh pod per call" : "Reuse warm pod"}
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          {reusePolicy === "Cooldown" && (
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Cooldown Seconds</span>
              <input
                type="number"
                min={0}
                value={cooldownSeconds}
                onChange={(e) => setCooldownSeconds(Number(e.target.value))}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
              />
            </label>
          )}

          {/* Cluster-Backed Secret Sets Dropdown + Chips */}
          <SecretMultiPicker
            label="Secret Sets (envFrom)"
            selected={selectedSecrets}
            options={orgSecrets}
            loading={secretsLoading}
            placeholder="Select a cluster secret to mount..."
            emptyText={`No Opaque secrets found in '${targetNs}'.`}
            onRefresh={() => void fetchClusterSecrets(targetNs)}
            onCreateHint={() => {
              setDrawerOpen(false);
              onNavigate("secrets");
            }}
            onChange={setSelectedSecrets}
            helperText="Queries live Kubernetes secrets in this organization (including External Secrets / kubectl secrets)."
          />

          {/* Cluster-Backed Image Pull Secrets Dropdown + Chips */}
          <SecretMultiPicker
            label="Image Pull Secrets"
            selected={selectedPullSecrets}
            options={orgPullSecrets}
            loading={secretsLoading}
            placeholder="Select a registry pull secret..."
            emptyText={`No dockerconfigjson pull secrets in '${targetNs}'.`}
            onRefresh={() => void fetchClusterSecrets(targetNs)}
            onCreateHint={() => {
              setDrawerOpen(false);
              onNavigate("secrets");
            }}
            onChange={setSelectedPullSecrets}
          />

          {/* Structured Environment Variables Editor */}
          <KeyValueEditor
            label="Environment Variables"
            rows={envRows}
            onChange={setEnvRows}
            keyPlaceholder="OPENAI_MODEL"
            valuePlaceholder="gpt-4o-mini"
            addLabel="Add Variable"
          />
        </form>
      </SlideOverDrawer>

      {/* Pod Logs Slide-Over Drawer */}
      <SlideOverDrawer
        open={Boolean(logTarget)}
        title="Pod Logs"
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

      {/* Delete Confirmation Modal */}
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete agent '${deleteTarget?.name}'?`}
        description={`This deletes the PipecatAgent CRD in namespace '${deleteTarget?.namespace}' and terminates its managed pod pool.`}
        confirmLabel="Delete Agent"
        busy={busy}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
