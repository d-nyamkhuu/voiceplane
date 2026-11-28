import React, { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  Code2,
  Container,
  History,
  Layers,
  Mic,
  Minus,
  Pencil,
  Plus,
  RefreshCw,
  RotateCw,
  Search,
  Terminal,
  Trash2,
  Upload
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type AgentObservabilitySpec,
  type AgentResponse,
  podDisplayState,
  type PodSummary,
  type SecretSetSummary,
  type TransportName
} from "../api/client";
import { AgentRevisionsDrawer } from "../components/AgentRevisionsDrawer";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  CodeEditor,
  ConfirmDialog,
  EmptyState,
  KeyValueEditor,
  ScopeGuardBanner,
  SecretMultiPicker,
  SegmentedPoolBar,
  SlideOverDrawer,
  TableSkeleton,
  type KeyValueRow,
  type OrgOption
} from "../components/ui";
import { BOT_TEMPLATES } from "./botTemplates";
import { parseTransferAllowlist } from "./transferAllowlist";

interface Props {
  agents: AgentResponse[];
  pods: PodSummary[];
  secrets: SecretSetSummary[];
  organizations: OrgOption[];
  canOperate: boolean;
  initialLoading: boolean;
  defaultRunnerImage: string;
  initialOpenDeploy?: boolean;
  onConsumeOpenDeploy?: () => void;
  onSwitchOrg: (ns: string) => void;
  onNavigate: (tab: string) => void;
  onOpenPlayground: (agentName: string) => void;
  onInspectPodLogs: (podName: string, podNamespace: string) => void;
  onRefresh: () => void;
}

type DrawerTab = "general" | "scaling" | "transports" | "secrets";

const TRANSPORTS: Array<{ value: TransportName; label: string }> = [
  { value: "livekit", label: "LiveKit" },
  { value: "smallwebrtc", label: "SmallWebRTC" },
  { value: "websocket", label: "WebSocket" },
  { value: "daily", label: "Daily" },
  { value: "sip", label: "SIP" },
  { value: "moq", label: "MOQ" }
];

const FREE_STUN_PRESETS: Array<{ label: string; servers: Array<{ urls: string[] }> }> = [
  {
    label: "Google + Cloudflare STUN",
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

function formatArgvInput(items?: string[] | null): string {
  if (!items || items.length === 0) return "";
  if (items.some((tok) => /\s|"|'/.test(tok))) {
    return JSON.stringify(items);
  }
  return items.join(" ");
}

function parseArgvInput(raw: string, fieldLabel: string): string[] | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("[")) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      throw new Error(`${fieldLabel} JSON array is invalid.`);
    }
    if (!Array.isArray(parsed) || !parsed.every((item) => typeof item === "string")) {
      throw new Error(`${fieldLabel} must be a JSON array of strings or space-separated tokens.`);
    }
    return parsed.length > 0 ? (parsed as string[]) : null;
  }
  const tokens = trimmed.match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g) ?? [];
  const cleaned = tokens.map((tok) => tok.replace(/^(['"])(.*)\1$/, "$2"));
  return cleaned.length > 0 ? cleaned : null;
}

export function Agents({
  agents,
  pods,
  secrets,
  organizations,
  canOperate,
  initialLoading,
  defaultRunnerImage,
  initialOpenDeploy,
  onConsumeOpenDeploy,
  onSwitchOrg,
  onNavigate,
  onOpenPlayground,
  onInspectPodLogs,
  onRefresh
}: Props) {
  const toast = useToast();
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const codeReqIdRef = useRef(0);
  const codeAbortRef = useRef<AbortController | null>(null);

  const shouldAutoOpenNew = Boolean(initialOpenDeploy && !isAllOrgs && canOperate);

  const [query, setQuery] = useState("");
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [scalingAgentKey, setScalingAgentKey] = useState<string | null>(null);
  const [restartingAgentKey, setRestartingAgentKey] = useState<string | null>(null);

  const [drawerOpen, setDrawerOpen] = useState(shouldAutoOpenNew);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>("general");
  const [dirty, setDirty] = useState(false);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [pendingTemplateId, setPendingTemplateId] = useState<string | null>(null);

  const [editing, setEditing] = useState(false);
  const [editingAgent, setEditingAgent] = useState<AgentResponse | null>(null);
  const [hadCodeBefore, setHadCodeBefore] = useState(false);
  const [deployMode, setDeployMode] = useState<"code" | "image">("code");
  const [botCode, setBotCode] = useState(
    shouldAutoOpenNew ? BOT_TEMPLATES[1].code : BOT_TEMPLATES[0].code
  );
  const [codeLoading, setCodeLoading] = useState(false);
  const [codeLoadError, setCodeLoadError] = useState<string | null>(null);
  const [targetNs, setTargetNs] = useState(activeNs);
  const [name, setName] = useState("my-voice-bot");
  const [image, setImage] = useState(defaultRunnerImage);
  const [commandInput, setCommandInput] = useState("");
  const [argsInput, setArgsInput] = useState("");
  const [runnerPort, setRunnerPort] = useState(8080);
  const [minAgents, setMinAgents] = useState(1);
  const [maxAgents, setMaxAgents] = useState(5);
  const [reusePolicy, setReusePolicy] = useState<"Never" | "Cooldown">("Never");
  const [cooldownSeconds, setCooldownSeconds] = useState(300);
  const [maxDurationSeconds, setMaxDurationSeconds] = useState(3600);
  const [idleTimeoutSeconds, setIdleTimeoutSeconds] = useState(300);
  // Kept from the loaded spec so a dashboard save never drops API-set observability fields.
  const [observability, setObservability] = useState<AgentObservabilitySpec>({});
  const [profile, setProfile] = useState("agent-1x");
  const [transport, setTransport] = useState<TransportName>("livekit");
  const [openTransportAccordion, setOpenTransportAccordion] = useState<string>("livekit");

  const [lkEnabled, setLkEnabled] = useState(true);
  const [lkUrl, setLkUrl] = useState("");
  const [lkSecretRef, setLkSecretRef] = useState("");
  const [dailyEnabled, setDailyEnabled] = useState(false);
  const [dailyApiUrl, setDailyApiUrl] = useState("");
  const [dailySecretRef, setDailySecretRef] = useState("");
  const [telephonyProviders, setTelephonyProviders] = useState<string[]>(
    ALL_TELEPHONY_PROVIDERS.map((p) => p.id)
  );
  const [transferAllowlistText, setTransferAllowlistText] = useState("");
  const transferAllowlistPreview = parseTransferAllowlist(transferAllowlistText);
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
  const [sipAllowSessionOverrides, setSipAllowSessionOverrides] = useState(false);
  const [moqEnabled, setMoqEnabled] = useState(true);
  const [moqRelayUrl, setMoqRelayUrl] = useState("");
  const [moqInternalRelayUrl, setMoqInternalRelayUrl] = useState("");
  const [moqVerifySsl, setMoqVerifySsl] = useState(true);
  const [moqAllowSessionOverrides, setMoqAllowSessionOverrides] = useState(false);
  const [selectedSecrets, setSelectedSecrets] = useState<string[]>([]);
  const [selectedPullSecrets, setSelectedPullSecrets] = useState<string[]>([]);
  const [envRows, setEnvRows] = useState<KeyValueRow[]>([]);
  const [clusterSecrets, setClusterSecrets] = useState<SecretSetSummary[]>([]);
  const [secretsLoading, setSecretsLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [deleteTarget, setDeleteTarget] = useState<AgentResponse | null>(null);
  const [revisionsAgent, setRevisionsAgent] = useState<AgentResponse | null>(null);
  const secretsReqIdRef = useRef(0);
  const secretsAbortRef = useRef<AbortController | null>(null);

  function cancelPendingCodeLoad() {
    codeAbortRef.current?.abort();
    codeAbortRef.current = null;
    codeReqIdRef.current += 1;
    setCodeLoading(false);
    setCodeLoadError(null);
  }

  function loadEditingAgentCode(agentName: string, agentNamespace: string) {
    codeAbortRef.current?.abort();
    const controller = new AbortController();
    codeAbortRef.current = controller;
    const codeReqId = ++codeReqIdRef.current;
    setCodeLoading(true);
    setCodeLoadError(null);
    setBotCode("");
    api
      .getAgentCode(agentName, agentNamespace, controller.signal)
      .then((res) => {
        if (codeReqId === codeReqIdRef.current && !controller.signal.aborted) {
          setBotCode(res.code);
          setCodeLoadError(null);
        }
      })
      .catch((err) => {
        if (
          codeReqId !== codeReqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setBotCode("");
        setCodeLoadError(`Failed to load bot.py: ${formatApiError(err)}`);
      })
      .finally(() => {
        if (codeReqId === codeReqIdRef.current) {
          setCodeLoading(false);
        }
      });
  }

  useEffect(() => {
    return () => {
      codeAbortRef.current?.abort();
      codeReqIdRef.current += 1;
      secretsAbortRef.current?.abort();
      secretsReqIdRef.current += 1;
    };
  }, []);

  async function fetchClusterSecrets(ns: string) {
    secretsAbortRef.current?.abort();
    const reqId = ++secretsReqIdRef.current;
    if (!canOperate || !ns || ns === "*") {
      setClusterSecrets([]);
      setSecretsLoading(false);
      return;
    }
    const controller = new AbortController();
    secretsAbortRef.current = controller;
    setSecretsLoading(true);
    try {
      const items = await api.listSecrets(ns, true, controller.signal);
      if (reqId !== secretsReqIdRef.current || controller.signal.aborted) return;
      setClusterSecrets(items);
    } catch (err) {
      if (
        reqId !== secretsReqIdRef.current ||
        controller.signal.aborted ||
        (err instanceof DOMException && err.name === "AbortError")
      ) {
        return;
      }
      setClusterSecrets(secrets.filter((s) => s.namespace === ns));
    } finally {
      if (reqId === secretsReqIdRef.current) setSecretsLoading(false);
    }
  }

  function closeDrawerNow() {
    cancelPendingCodeLoad();
    setDrawerOpen(false);
    setDirty(false);
  }

  function requestCloseDrawer() {
    if (dirty && !busy) {
      setConfirmDiscard(true);
      return;
    }
    closeDrawerNow();
  }

  function resetNewDrawerState() {
    setEditing(false);
    setEditingAgent(null);
    setHadCodeBefore(false);
    setDrawerTab("general");
    setDirty(false);
    setDeployMode("code");
    setBotCode(BOT_TEMPLATES[1].code);
    setCodeLoading(false);
    setCodeLoadError(null);
    setTargetNs(activeNs);
    setName("my-voice-bot");
    setImage(defaultRunnerImage);
    setCommandInput("");
    setArgsInput("");
    setRunnerPort(8080);
    setMinAgents(1);
    setMaxAgents(5);
    setReusePolicy("Never");
    setCooldownSeconds(300);
    setMaxDurationSeconds(3600);
    setIdleTimeoutSeconds(300);
    setObservability({});
    setProfile("agent-1x");
    setTransport("livekit");
    setOpenTransportAccordion("livekit");
    setLkEnabled(true);
    setLkUrl("");
    setLkSecretRef("");
    setDailyEnabled(false);
    setDailyApiUrl("");
    setDailySecretRef("");
    setTelephonyProviders(ALL_TELEPHONY_PROVIDERS.map((p) => p.id));
    setTransferAllowlistText("");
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
    setSipAllowSessionOverrides(false);
    setMoqEnabled(true);
    setMoqRelayUrl("");
    setMoqInternalRelayUrl("");
    setMoqVerifySsl(true);
    setMoqAllowSessionOverrides(false);
    setSelectedSecrets([]);
    setSelectedPullSecrets([]);
    setEnvRows([]);
    setError(null);
    setDrawerOpen(true);
  }

  function openNewDrawer() {
    if (isAllOrgs || !canOperate) return;
    cancelPendingCodeLoad();
    resetNewDrawerState();
    void fetchClusterSecrets(activeNs);
  }

  const [prevAutoOpenNew, setPrevAutoOpenNew] = useState(shouldAutoOpenNew);
  if (shouldAutoOpenNew !== prevAutoOpenNew) {
    setPrevAutoOpenNew(shouldAutoOpenNew);
    if (shouldAutoOpenNew) {
      resetNewDrawerState();
    }
  }

  useEffect(() => {
    if (!shouldAutoOpenNew) return;
    codeAbortRef.current?.abort();
    codeAbortRef.current = null;
    codeReqIdRef.current += 1;
    onConsumeOpenDeploy?.();
    const controller = new AbortController();
    secretsAbortRef.current?.abort();
    secretsAbortRef.current = controller;
    const reqId = ++secretsReqIdRef.current;
    void api
      .listSecrets(activeNs, true, controller.signal)
      .then((items) => {
        if (reqId === secretsReqIdRef.current && !controller.signal.aborted) {
          setClusterSecrets(items);
        }
      })
      .catch(() => {
        // fallback to props secrets via effectiveSecrets
      });
    return () => {
      controller.abort();
    };
  }, [shouldAutoOpenNew, activeNs, onConsumeOpenDeploy]);

  function openEditDrawer(agent: AgentResponse) {
    if (!canOperate) return;
    const isCodeAgent = Boolean(agent.spec.codeConfigMap);
    setEditing(true);
    setEditingAgent(agent);
    setHadCodeBefore(isCodeAgent);
    setDrawerTab("general");
    setDirty(false);
    setDeployMode(isCodeAgent ? "code" : "image");
    setTargetNs(agent.namespace);
    setName(agent.name);
    setImage(agent.spec.image);
    setCommandInput(formatArgvInput(agent.spec.command));
    setArgsInput(formatArgvInput(agent.spec.args));
    setRunnerPort(agent.spec.runnerPort ?? 8080);
    setMinAgents(agent.spec.scaling.minAgents);
    setMaxAgents(agent.spec.scaling.maxAgents);
    setReusePolicy(agent.spec.scaling.reusePolicy);
    setCooldownSeconds(agent.spec.scaling.cooldownSeconds);
    setMaxDurationSeconds(agent.spec.session?.maxDurationSeconds ?? 3600);
    setIdleTimeoutSeconds(agent.spec.session?.idleTimeoutSeconds ?? 300);
    setObservability(agent.spec.observability ?? {});
    setProfile(agent.spec.agentProfile);
    const tr = agent.spec.transports;
    setTransport(tr.default);
    setOpenTransportAccordion(tr.default);
    setLkEnabled(tr.livekit?.enabled ?? true);
    setLkUrl(tr.livekit?.url || "");
    setLkSecretRef(tr.livekit?.secretRef || "");
    setDailyEnabled(Boolean(tr.daily?.enabled));
    setDailyApiUrl(tr.daily?.apiUrl || "");
    setDailySecretRef(tr.daily?.secretRef || "");
    setTelephonyProviders(
      tr.websocket?.telephonyProviders ?? ALL_TELEPHONY_PROVIDERS.map((p) => p.id)
    );
    setTransferAllowlistText((tr.transferAllowlist ?? []).join("\n"));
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
    setSipAllowSessionOverrides(Boolean(tr.sip?.allowSessionOverrides));
    setMoqEnabled(tr.moq?.enabled ?? true);
    setMoqRelayUrl(tr.moq?.relayUrl || "");
    setMoqInternalRelayUrl(tr.moq?.internalRelayUrl || "");
    setMoqVerifySsl(tr.moq?.verifySsl ?? true);
    setMoqAllowSessionOverrides(Boolean(tr.moq?.allowSessionOverrides));
    setSelectedSecrets(agent.spec.secretRefs || []);
    setSelectedPullSecrets(agent.spec.imagePullSecrets || []);
    setEnvRows((agent.spec.env || []).map((e) => ({ key: e.name, value: e.value })));
    setError(null);
    setDrawerOpen(true);
    void fetchClusterSecrets(agent.namespace);

    if (isCodeAgent) {
      loadEditingAgentCode(agent.name, agent.namespace);
    } else {
      cancelPendingCodeLoad();
      setBotCode(BOT_TEMPLATES[0].code);
    }
  }

  function handleUploadPyFile(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        cancelPendingCodeLoad();
        setBotCode(reader.result);
        setDirty(true);
        setError(null);
        toast.info(`Loaded ${file.name}`);
      }
    };
    reader.readAsText(file);
    e.target.value = "";
  }

  function applyTemplate(tplId: string) {
    const tpl = BOT_TEMPLATES.find((t) => t.id === tplId);
    if (!tpl) return;
    cancelPendingCodeLoad();
    setBotCode(tpl.code);
    setDirty(true);
    setError(null);
    toast.info(`Applied template: ${tpl.label}`);
  }

  const codeSaveBlocked = deployMode === "code" && Boolean(codeLoadError);

  async function handleDeploy(e: React.FormEvent) {
    e.preventDefault();
    if (codeLoading || codeSaveBlocked) {
      setDrawerTab("general");
      return;
    }
    if (!name.trim()) {
      setDrawerTab("general");
      setError("Agent Name is required.");
      return;
    }
    if (deployMode === "code" && !botCode.trim()) {
      setDrawerTab("general");
      setError("bot.py source code is required.");
      return;
    }
    if (deployMode === "image" && !image.trim()) {
      setDrawerTab("general");
      setError("Container Image is required.");
      return;
    }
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

      const transferAllowlist = parseTransferAllowlist(transferAllowlistText);
      if (transferAllowlist.errors.length > 0) {
        throw new Error(`Transfer allowlist: ${transferAllowlist.errors.join("; ")}`);
      }

      const parsedCommand =
        deployMode === "image"
          ? parseArgvInput(commandInput, "Container Command")
          : editingAgent?.spec.command ?? null;
      const parsedArgs =
        deployMode === "image"
          ? parseArgvInput(argsInput, "Container Args")
          : editingAgent?.spec.args ?? null;
      const clampedPort = Math.max(1, Math.min(65535, Math.round(runnerPort) || 8080));
      const clampedMaxDuration = Math.max(
        30,
        Math.min(14400, Math.round(maxDurationSeconds) || 3600)
      );
      const clampedIdleTimeout = Math.max(
        10,
        Math.min(3600, Math.round(idleTimeoutSeconds) || 300)
      );

      const resolvedImage =
        deployMode === "code" ? image.trim() || defaultRunnerImage : image.trim();
      const baseSpec = editing ? editingAgent?.spec : undefined;
      const baseTr = baseSpec?.transports;

      await api.upsertAgent(
        name.trim(),
        {
          ...baseSpec,
          image: resolvedImage,
          command: parsedCommand,
          args: parsedArgs,
          runnerPort: deployMode === "image" ? clampedPort : baseSpec?.runnerPort ?? 8080,
          agentProfile: profile,
          scaling: {
            coldStartTimeoutSeconds: baseSpec?.scaling?.coldStartTimeoutSeconds ?? 60,
            minAgents,
            maxAgents: Math.max(maxAgents, minAgents),
            cooldownSeconds,
            reusePolicy
          },
          session: {
            drainGracePeriodSeconds: baseSpec?.session?.drainGracePeriodSeconds ?? 3600,
            maxDurationSeconds: clampedMaxDuration,
            idleTimeoutSeconds: clampedIdleTimeout
          },
          transports: {
            default: transport,
            transferAllowlist: transferAllowlist.entries,
            livekit: {
              ...baseTr?.livekit,
              enabled: lkEnabled || transport === "livekit",
              url: lkUrl.trim() || null,
              secretRef: lkSecretRef || null
            },
            daily: {
              ...baseTr?.daily,
              enabled: dailyEnabled || transport === "daily",
              apiUrl: dailyApiUrl.trim() || null,
              secretRef: dailySecretRef || null
            },
            websocket: {
              ...baseTr?.websocket,
              enabled: baseTr?.websocket?.enabled ?? true,
              telephonyProviders
            },
            smallwebrtc: {
              ...baseTr?.smallwebrtc,
              enabled: swEnabled || transport === "smallwebrtc",
              iceServers: parsedIceServers,
              internalIceServers: parsedInternalIceServers,
              secretRef: swSecretRef || null,
              iceCredentialsUrl: swIceCredentialsUrl.trim() || null,
              iceProvider: swIceProvider || null
            },
            sip: {
              ...baseTr?.sip,
              enabled: sipEnabled || transport === "sip",
              domain: sipDomain.trim() || null,
              user: sipUser.trim() || null,
              transport: sipProto,
              allowSessionOverrides: sipAllowSessionOverrides
            },
            moq: {
              ...baseTr?.moq,
              enabled: moqEnabled || transport === "moq",
              relayUrl: moqRelayUrl.trim() || null,
              internalRelayUrl: moqInternalRelayUrl.trim() || null,
              verifySsl: moqVerifySsl,
              allowSessionOverrides: moqAllowSessionOverrides
            }
          },
          secretRefs: selectedSecrets,
          imagePullSecrets: selectedPullSecrets,
          env: parsedEnv,
          observability: {
            ...baseSpec?.observability,
            ...observability
          }
        },
        targetNs,
        {
          ...(deployMode === "code"
            ? { botCode }
            : hadCodeBefore
              ? { clearBotCode: true }
              : {}),
          // The spec was captured when the drawer opened: a concurrent change since then
          // gets a 409 instead of being silently overwritten.
          ...(editing && editingAgent?.generation != null
            ? { expectedGeneration: editingAgent.generation }
            : {})
        }
      );
      cancelPendingCodeLoad();
      setDirty(false);
      setDrawerOpen(false);
      toast.success(
        editing ? `Rolled out '${name.trim()}'` : `Deployed '${name.trim()}'`,
        `Namespace ${targetNs} · target ${minAgents} warm pod${minAgents === 1 ? "" : "s"}`
      );
      onRefresh();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleScale(agent: AgentResponse, deltaMin: number) {
    const key = `${agent.namespace}/${agent.name}`;
    if (scalingAgentKey === key) return;
    const nextMin = Math.max(
      0,
      Math.min(agent.spec.scaling.maxAgents, agent.spec.scaling.minAgents + deltaMin)
    );
    if (nextMin === agent.spec.scaling.minAgents) return;
    setScalingAgentKey(key);
    try {
      await api.scaleAgent(agent.name, nextMin, agent.spec.scaling.maxAgents, agent.namespace);
      toast.success(`Scaled '${agent.name}'`, `Warm target set to ${nextMin} pods.`);
      onRefresh();
    } catch (err) {
      toast.error(`Failed to scale '${agent.name}'`, formatApiError(err));
    } finally {
      setScalingAgentKey(null);
    }
  }

  async function handleRestart(agent: AgentResponse) {
    const key = `${agent.namespace}/${agent.name}`;
    if (restartingAgentKey === key) return;
    setRestartingAgentKey(key);
    try {
      const updated = await api.restartAgent(agent.name, agent.namespace);
      toast.success(
        `Rolling restart triggered for '${agent.name}'`,
        `Cycling warm pods to rev-${updated.revision.slice(0, 7)} while draining live calls.`
      );
      onRefresh();
    } catch (err) {
      toast.error(`Failed to restart '${agent.name}'`, formatApiError(err));
    } finally {
      setRestartingAgentKey(null);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteAgent(deleteTarget.name, deleteTarget.namespace);
      toast.success(`Deleted agent '${deleteTarget.name}'`);
      setDeleteTarget(null);
      onRefresh();
    } catch (err) {
      toast.error("Delete failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const effectiveSecrets =
    clusterSecrets.length > 0 ? clusterSecrets : secrets.filter((s) => s.namespace === targetNs);
  const orgSecrets = effectiveSecrets.filter((s) => s.type !== "kubernetes.io/dockerconfigjson");
  const orgPullSecrets = effectiveSecrets.filter(
    (s) => s.type === "kubernetes.io/dockerconfigjson"
  );
  const knownImages = Array.from(
    new Set(["voiceplane/example-livekit-agent:dev", ...agents.map((a) => a.spec.image)])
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

  const colCount = isAllOrgs ? 8 : 7;

  return (
    <div className="space-y-5">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to deploy new agents. You can still inspect, scale, or update existing agents below."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Agents &amp; Pools</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Pre-warmed <code className="rounded bg-slate-100 px-1 py-0.5">VoiceAgent</code>{" "}
            workloads with zero-downtime call draining.
          </p>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-4">
          <div className="hidden items-center gap-3 text-xs text-slate-600 sm:flex">
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
              <span className="h-2.5 w-2.5 rounded-xs bg-emerald-500" /> Warm
            </span>
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
              <span className="h-2.5 w-2.5 rounded-xs bg-indigo-600" /> Active
            </span>
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
              <span className="h-2.5 w-2.5 rounded-xs bg-amber-500" /> Draining
            </span>
          </div>
          {canOperate && (
            <button
              type="button"
              onClick={openNewDrawer}
              disabled={isAllOrgs}
              title={isAllOrgs ? "Select a specific organization to deploy an agent" : undefined}
              className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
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
          className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
        />
      </div>

      {/* High-density Agents Table */}
      {initialLoading ? (
        <TableSkeleton rows={4} cols={colCount} />
      ) : filteredAgents.length === 0 ? (
        <EmptyState
          icon={Layers}
          title={agents.length === 0 ? "No agents deployed yet" : "No agents match your filter"}
          description={
            agents.length === 0
              ? "Deploy a Python bot.py or container image to maintain a warm voice agent pool."
              : "Try clearing or shortening your search query."
          }
          action={
            agents.length === 0 && canOperate && !isAllOrgs ? (
              <button
                type="button"
                onClick={openNewDrawer}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                <Plus className="h-3.5 w-3.5" /> Deploy Agent
              </button>
            ) : undefined
          }
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="px-3 py-3">Agent</th>
                  {isAllOrgs && <th className="whitespace-nowrap px-3 py-3">Namespace</th>}
                  <th className="whitespace-nowrap px-3 py-3">Revision</th>
                  <th className="whitespace-nowrap px-3 py-3">Transport</th>
                  <th className="whitespace-nowrap px-3 py-3">Pool Capacity</th>
                  <th className="whitespace-nowrap px-3 py-3">Warm Target</th>
                  <th className="whitespace-nowrap px-3 py-3">Status</th>
                  <th className="whitespace-nowrap px-3 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {filteredAgents.map((agent) => {
                  const rowKey = `${agent.namespace}/${agent.name}`;
                  const isExpanded = expandedKey === rowKey;
                  const isScaling = scalingAgentKey === rowKey;
                  const isRestarting = restartingAgentKey === rowKey;
                  const agentPods = pods.filter(
                    (p) => p.agentName === agent.name && p.namespace === agent.namespace
                  );
                  const waitingPods = agentPods.filter((p) => Boolean(p.waitingReason));
                  const hasDiagnostics = Boolean(agent.statusMessage) || waitingPods.length > 0;
                  return (
                    <React.Fragment key={rowKey}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="px-3 py-3.5">
                          <div className="flex items-start gap-2">
                            <button
                              type="button"
                              onClick={() => setExpandedKey(isExpanded ? null : rowKey)}
                              aria-expanded={isExpanded}
                              aria-label={`Toggle pods for ${agent.name}`}
                              className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded text-slate-400 hover:bg-slate-200/60 hover:text-slate-700"
                              title="Toggle pod instances"
                            >
                              {isExpanded ? (
                                <ChevronDown className="h-3.5 w-3.5" />
                              ) : (
                                <ChevronRight className="h-3.5 w-3.5" />
                              )}
                            </button>
                            <div className="min-w-0">
                              <div className="flex flex-wrap items-center gap-1.5 font-semibold text-slate-900">
                                <span className="whitespace-nowrap">{agent.name}</span>
                                {agent.spec.codeConfigMap && (
                                  <span
                                    title={`Mounted from ConfigMap ${agent.spec.codeConfigMap}`}
                                    className="inline-flex items-center gap-0.5 whitespace-nowrap rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-indigo-700"
                                  >
                                    <Code2 className="h-2.5 w-2.5" /> bot.py
                                  </span>
                                )}
                                <span className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] font-medium text-slate-600">
                                  {agent.spec.agentProfile}
                                </span>
                              </div>
                              <div
                                title={agent.spec.image}
                                className="mt-0.5 max-w-[205px] truncate font-mono text-[11px] text-slate-500"
                              >
                                {agent.spec.image}
                              </div>
                            </div>
                          </div>
                        </td>
                        {isAllOrgs && (
                          <td className="whitespace-nowrap px-3 py-3.5">
                            <span className="whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                              {agent.namespace}
                            </span>
                          </td>
                        )}
                        <td className="whitespace-nowrap px-3 py-3.5">
                          <div className="flex flex-col items-start gap-1">
                            <button
                              type="button"
                              onClick={() => setRevisionsAgent(agent)}
                              className="inline-flex min-h-[26px] items-center gap-1 whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700 transition hover:bg-indigo-50 hover:text-indigo-700"
                              title="View revision history, rollback & canary rollout"
                            >
                              <History className="h-3 w-3 text-slate-400" />
                              rev-{agent.revision.slice(0, 7)}
                            </button>
                            {agent.spec.canary && agent.spec.canary.weight > 0 && (
                              <span className="whitespace-nowrap rounded bg-amber-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-amber-800">
                                canary {agent.spec.canary.weight}%
                              </span>
                            )}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-3 py-3.5">
                          <span className="whitespace-nowrap rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-medium text-indigo-700 uppercase">
                            {agent.spec.transports.default}
                          </span>
                        </td>
                        <td className="whitespace-nowrap px-3 py-3.5">
                          <SegmentedPoolBar
                            warm={agent.counts.warm}
                            active={agent.counts.active}
                            draining={agent.counts.draining}
                            pending={agent.counts.pending}
                            max={agent.spec.scaling.maxAgents}
                          />
                        </td>
                        <td className="whitespace-nowrap px-3 py-3.5">
                          <div className="inline-flex items-center gap-1.5 whitespace-nowrap">
                            {canOperate ? (
                              <div className="inline-flex items-center rounded-lg border border-slate-200 bg-white">
                                <button
                                  type="button"
                                  onClick={() => void handleScale(agent, -1)}
                                  disabled={isScaling || agent.spec.scaling.minAgents <= 0}
                                  className="flex h-7 w-7 items-center justify-center text-slate-600 hover:bg-slate-50 disabled:opacity-30"
                                  aria-label={`Decrease warm target for ${agent.name}`}
                                >
                                  <Minus className="h-3 w-3" />
                                </button>
                                <span className="min-w-[26px] border-x border-slate-200 px-1.5 py-0.5 text-center font-mono text-xs font-semibold text-slate-900 tabular-nums">
                                  {isScaling ? (
                                    <RefreshCw className="mx-auto h-3 w-3 animate-spin text-indigo-600" />
                                  ) : (
                                    agent.spec.scaling.minAgents
                                  )}
                                </span>
                                <button
                                  type="button"
                                  onClick={() => void handleScale(agent, 1)}
                                  disabled={
                                    isScaling ||
                                    agent.spec.scaling.minAgents >= agent.spec.scaling.maxAgents
                                  }
                                  className="flex h-7 w-7 items-center justify-center text-slate-600 hover:bg-slate-50 disabled:opacity-30"
                                  aria-label={`Increase warm target for ${agent.name}`}
                                >
                                  <Plus className="h-3 w-3" />
                                </button>
                              </div>
                            ) : (
                              <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-700 tabular-nums">
                                {agent.spec.scaling.minAgents}
                              </span>
                            )}
                            <span className="whitespace-nowrap text-[11px] text-slate-400 tabular-nums">
                              max {agent.spec.scaling.maxAgents}
                            </span>
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-3 py-3.5">
                          <StatusBadge status={agent.phase} />
                        </td>
                        <td className="whitespace-nowrap px-3 py-3.5 text-right">
                          {canOperate ? (
                            <div className="inline-flex items-center gap-1">
                              {!isAllOrgs && (
                                <button
                                  type="button"
                                  onClick={() => onOpenPlayground(agent.name)}
                                  className="inline-flex h-7 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                                  title="Test in Voice Playground"
                                >
                                  <Mic className="h-3.5 w-3.5" /> Test
                                </button>
                              )}
                              <button
                                type="button"
                                onClick={() => void handleRestart(agent)}
                                disabled={isRestarting}
                                aria-label={`Rolling restart ${agent.name}`}
                                className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 hover:border-indigo-300 hover:text-indigo-600 disabled:opacity-40"
                                title="Rolling Restart — cycle warm pods cleanly"
                              >
                                <RotateCw
                                  className={`h-3.5 w-3.5 ${isRestarting ? "animate-spin text-indigo-600" : ""}`}
                                />
                              </button>
                              <button
                                type="button"
                                onClick={() => openEditDrawer(agent)}
                                aria-label={`Edit ${agent.name}`}
                                className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-600 hover:border-indigo-300 hover:text-indigo-600"
                                title="Edit agent / rolling update"
                              >
                                <Pencil className="h-3.5 w-3.5" />
                              </button>
                              <button
                                type="button"
                                onClick={() => setDeleteTarget(agent)}
                                aria-label={`Delete ${agent.name}`}
                                className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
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

                      {hasDiagnostics && (
                        <tr className="bg-rose-50/50">
                          <td colSpan={colCount} className="px-4 py-2.5">
                            <div className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-rose-200/90 bg-white px-3 py-2 text-xs text-rose-900">
                              <div className="flex min-w-0 items-start gap-2">
                                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-600" />
                                <div className="min-w-0 space-y-0.5">
                                  {agent.statusMessage && (
                                    <div className="font-medium text-rose-800">
                                      {agent.statusMessage}
                                    </div>
                                  )}
                                  {waitingPods.map((wp) => (
                                    <div
                                      key={wp.name}
                                      className="text-[11px] text-rose-700"
                                    >
                                      Pod <code className="font-mono font-semibold">{wp.name}</code>:{" "}
                                      <code className="rounded bg-rose-100 px-1 py-0.5 font-mono font-semibold text-rose-800">
                                        {wp.waitingReason}
                                      </code>
                                      {wp.waitingMessage ? ` — ${wp.waitingMessage}` : ""}
                                    </div>
                                  ))}
                                </div>
                              </div>
                              {waitingPods[0] && (
                                <button
                                  type="button"
                                  onClick={() =>
                                    onInspectPodLogs(waitingPods[0].name, waitingPods[0].namespace)
                                  }
                                  className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-rose-200 bg-rose-50 px-2 text-[11px] font-semibold text-rose-700 hover:bg-rose-100"
                                >
                                  <Terminal className="h-3 w-3" /> Inspect Pod
                                </button>
                              )}
                            </div>
                          </td>
                        </tr>
                      )}

                      {isExpanded && (
                        <tr className="bg-slate-50/70">
                          <td colSpan={colCount} className="px-6 py-4">
                            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2 text-[11px] font-semibold text-slate-500 uppercase">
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
                                    onClick={() => onInspectPodLogs(p.name, p.namespace)}
                                    className={`inline-flex items-center gap-2 rounded-lg border bg-white px-3 py-1.5 text-xs shadow-2xs transition hover:border-indigo-300 ${
                                      p.waitingReason ? "border-rose-300" : "border-slate-200"
                                    }`}
                                  >
                                    <Terminal className="h-3.5 w-3.5 text-slate-400" />
                                    <span className="font-mono font-medium text-slate-800">
                                      {p.name}
                                    </span>
                                    <StatusBadge status={podDisplayState(p)} />
                                    {p.waitingReason && (
                                      <span className="rounded bg-rose-100 px-1.5 py-0.5 font-mono text-[10px] font-semibold text-rose-700">
                                        {p.waitingReason}
                                      </span>
                                    )}
                                  </button>
                                ))}
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Wider Tabbed Deploy / Edit Agent Slide-Over Drawer */}
      <SlideOverDrawer
        open={drawerOpen}
        title={editing ? `Edit Agent · ${name}` : "Deploy New Agent"}
        subtitle={`Namespace: ${targetNs}${editing ? " · Zero-downtime rolling update" : ""}`}
        widthClass={drawerTab === "general" && deployMode === "code" ? "max-w-3xl" : "max-w-2xl"}
        onClose={requestCloseDrawer}
        footer={
          <div className="flex w-full items-center justify-between gap-2">
            <span className="text-[11px] text-slate-500">
              {dirty ? "Unsaved changes" : "All fields ready"}
            </span>
            <div className="flex items-center gap-2.5">
              <button
                type="button"
                onClick={requestCloseDrawer}
                className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                Cancel
              </button>
              <button
                type="submit"
                form="deploy-agent-form"
                disabled={busy || codeLoading || codeSaveBlocked}
                className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
              >
                {busy
                  ? "Deploying..."
                  : codeLoading
                    ? "Loading code..."
                    : codeSaveBlocked
                      ? "Reload bot.py to Save"
                      : editing
                        ? "Save & Roll Out"
                        : "Deploy Agent"}
              </button>
            </div>
          </div>
        }
      >
        <form id="deploy-agent-form" onSubmit={handleDeploy} className="space-y-5">
          {codeSaveBlocked && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-800">
              <div className="min-w-0 flex-1">
                <div className="font-semibold">Unable to load existing bot.py</div>
                <div className="mt-0.5 text-rose-700">
                  {codeLoadError} Saving is disabled to avoid overwriting live code. Retry loading,
                  edit/upload new code, or switch to Custom Image mode.
                </div>
              </div>
              {editingAgent && (
                <button
                  type="button"
                  onClick={() => loadEditingAgentCode(editingAgent.name, editingAgent.namespace)}
                  disabled={codeLoading}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-md border border-rose-300 bg-white px-2.5 py-1.5 text-xs font-semibold text-rose-800 hover:bg-rose-100 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${codeLoading ? "animate-spin" : ""}`} />
                  Retry
                </button>
              )}
            </div>
          )}
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}

          {/* Drawer Section Tabs */}
          <div className="flex flex-wrap gap-1 rounded-xl border border-slate-200 bg-slate-50 p-1 text-xs">
            {(
              [
                { id: "general", label: "General & Code" },
                { id: "scaling", label: "Scaling & Compute" },
                { id: "transports", label: "Transports" },
                {
                  id: "secrets",
                  label: `Secrets & Env${selectedSecrets.length + envRows.length > 0 ? ` (${selectedSecrets.length + envRows.length})` : ""}`
                }
              ] as const
            ).map((t) => (
              <button
                key={t.id}
                type="button"
                onClick={() => setDrawerTab(t.id)}
                className={`flex-1 whitespace-nowrap rounded-lg px-3 py-1.5 font-semibold transition ${
                  drawerTab === t.id
                    ? "bg-white text-indigo-700 shadow-2xs ring-1 ring-slate-200/80"
                    : "text-slate-600 hover:text-slate-900"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>

          {/* TAB 1: GENERAL & CODE */}
          {drawerTab === "general" && (
            <div className="space-y-4">
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Agent Name</span>
                <input
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value);
                    setDirty(true);
                  }}
                  disabled={editing}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 disabled:bg-slate-100 disabled:text-slate-500"
                />
              </label>

              <div className="space-y-1.5 text-xs">
                <span className="block font-semibold text-slate-800">Deployment Source</span>
                <div className="grid grid-cols-2 rounded-lg border border-slate-200 bg-slate-50 p-1">
                  <button
                    type="button"
                    onClick={() => {
                      setDeployMode("code");
                      setDirty(true);
                      if (!image.trim() || image === "voiceplane/example-livekit-agent:dev") {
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
                    onClick={() => {
                      setDeployMode("image");
                      setDirty(true);
                    }}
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
                <div className="space-y-2.5 rounded-xl border border-indigo-200/80 bg-indigo-50/30 p-3.5 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-semibold text-slate-800">
                      bot.py Source{" "}
                      <span className="font-normal text-slate-500">
                        (mounted read-only via ConfigMap)
                      </span>
                    </span>
                    <div className="flex shrink-0 items-center gap-2">
                      <select
                        value=""
                        aria-label="Load Python bot template"
                        onChange={(e) => {
                          if (!e.target.value) return;
                          if (dirty) {
                            setPendingTemplateId(e.target.value);
                          } else {
                            applyTemplate(e.target.value);
                          }
                        }}
                        className="rounded-md border border-slate-200 bg-white py-1.5 pl-2.5 text-xs font-medium text-slate-700"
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
                        className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border border-indigo-200 bg-white px-2.5 py-1.5 text-xs font-semibold text-indigo-700 hover:bg-indigo-50"
                      >
                        <Upload className="h-3.5 w-3.5" /> Upload .py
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
                  <CodeEditor
                    rows={14}
                    value={botCode}
                    placeholder={
                      codeLoading ? "Loading bot.py from Kubernetes ConfigMap..." : undefined
                    }
                    onChange={(val) => {
                      setBotCode(val);
                      if (codeLoadError) setCodeLoadError(null);
                      setDirty(true);
                    }}
                    disabled={codeLoading}
                    required={deployMode === "code"}
                  />
                  <div className="flex items-center justify-between gap-2 text-[11px] text-slate-500">
                    <span>
                      Validated with Python AST before rollout · Tab inserts 4 spaces
                    </span>
                    <span className="shrink-0 whitespace-nowrap font-mono tabular-nums">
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
                    onChange={(e) => {
                      setImage(e.target.value);
                      setDirty(true);
                    }}
                    required
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                  <datalist id="known-agent-images">
                    {Array.from(new Set([defaultRunnerImage, ...knownImages])).map((img) => (
                      <option key={img} value={img} />
                    ))}
                  </datalist>
                </label>
                {deployMode === "image" && knownImages.length > 1 && (
                  <div className="flex flex-wrap gap-1.5 pt-1">
                    {knownImages.slice(0, 4).map((img) => (
                      <button
                        key={img}
                        type="button"
                        onClick={() => {
                          setImage(img);
                          setDirty(true);
                        }}
                        className={`rounded-md border px-2 py-1 font-mono text-[11px] transition ${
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

              {deployMode === "image" && (
                <div className="space-y-3 rounded-xl border border-slate-200 bg-slate-50/70 p-3.5 text-xs">
                  <div className="font-semibold text-slate-800">
                    Custom Container Runtime Options{" "}
                    <span className="font-normal text-slate-500">
                      (optional overrides for image ENTRYPOINT / CMD / port)
                    </span>
                  </div>
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                    <label className="block sm:col-span-2">
                      <span className="font-medium text-slate-700">Command (ENTRYPOINT)</span>
                      <input
                        value={commandInput}
                        onChange={(e) => {
                          setCommandInput(e.target.value);
                          setDirty(true);
                        }}
                        placeholder='e.g. python -m app.runner or ["python","-m","bot"]'
                        className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                      />
                    </label>
                    <label className="block">
                      <span className="font-medium text-slate-700">Runner HTTP Port</span>
                      <input
                        type="number"
                        min={1}
                        max={65535}
                        value={runnerPort}
                        onChange={(e) => {
                          setRunnerPort(Number(e.target.value));
                          setDirty(true);
                        }}
                        className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                      />
                    </label>
                  </div>
                  <label className="block">
                    <span className="font-medium text-slate-700">Arguments (CMD)</span>
                    <input
                      value={argsInput}
                      onChange={(e) => {
                        setArgsInput(e.target.value);
                        setDirty(true);
                      }}
                      placeholder='e.g. --log-level info or ["--workers","1"]'
                      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                    />
                  </label>
                </div>
              )}
            </div>
          )}

          {/* TAB 2: SCALING & COMPUTE */}
          {drawerTab === "scaling" && (
            <div className="space-y-4">
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Compute Profile</span>
                <select
                  value={profile}
                  onChange={(e) => {
                    setProfile(e.target.value);
                    setDirty(true);
                  }}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900"
                >
                  <option value="agent-1x">agent-1x (0.5 vCPU / 1Gi)</option>
                  <option value="agent-2x">agent-2x (1.0 vCPU / 2Gi)</option>
                  <option value="agent-3x">agent-3x (1.5 vCPU / 3Gi)</option>
                  <option value="agent-gpu-small">agent-gpu-small (2 vCPU / 8Gi / 1 GPU)</option>
                </select>
              </label>

              <div className="grid grid-cols-2 gap-3">
                <div className="text-xs">
                  <div className="font-semibold text-slate-800">Min Agents (Warm)</div>
                  <div className="mt-1.5 flex items-center rounded-lg border border-slate-300 bg-white">
                    <button
                      type="button"
                      onClick={() => {
                        setMinAgents((v) => Math.max(0, v - 1));
                        setDirty(true);
                      }}
                      aria-label="Decrease min agents"
                      className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                    >
                      <Minus className="h-3.5 w-3.5" />
                    </button>
                    <input
                      type="number"
                      min={0}
                      value={minAgents}
                      onChange={(e) => {
                        setMinAgents(Math.max(0, Number(e.target.value)));
                        setDirty(true);
                      }}
                      className="w-full border-x border-slate-200 py-1.5 text-center font-mono text-xs font-semibold text-slate-900"
                    />
                    <button
                      type="button"
                      onClick={() => {
                        setMinAgents((v) => v + 1);
                        setDirty(true);
                      }}
                      aria-label="Increase min agents"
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
                      onClick={() => {
                        setMaxAgents((v) => Math.max(1, v - 1));
                        setDirty(true);
                      }}
                      aria-label="Decrease max agents"
                      className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                    >
                      <Minus className="h-3.5 w-3.5" />
                    </button>
                    <input
                      type="number"
                      min={1}
                      value={maxAgents}
                      onChange={(e) => {
                        setMaxAgents(Math.max(1, Number(e.target.value)));
                        setDirty(true);
                      }}
                      className="w-full border-x border-slate-200 py-1.5 text-center font-mono text-xs font-semibold text-slate-900"
                    />
                    <button
                      type="button"
                      onClick={() => {
                        setMaxAgents((v) => v + 1);
                        setDirty(true);
                      }}
                      aria-label="Increase max agents"
                      className="px-3 py-2 text-slate-600 hover:bg-slate-50"
                    >
                      <Plus className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>
              </div>

              <div className="text-xs">
                <div className="font-semibold text-slate-800">Pod Reuse Policy</div>
                <div className="mt-1.5 grid grid-cols-2 gap-2.5">
                  {(["Never", "Cooldown"] as const).map((p) => {
                    const selected = reusePolicy === p;
                    return (
                      <button
                        key={p}
                        type="button"
                        onClick={() => {
                          setReusePolicy(p);
                          setDirty(true);
                        }}
                        className={`rounded-xl border px-3.5 py-2.5 text-left transition ${
                          selected
                            ? "border-indigo-600 bg-indigo-50/40 ring-1 ring-indigo-600"
                            : "border-slate-200 bg-white hover:bg-slate-50"
                        }`}
                      >
                        <div className="font-semibold text-slate-900">{p}</div>
                        <div className="mt-0.5 text-[11px] text-slate-500">
                          {p === "Never"
                            ? "Clean isolated pod per session (recommended)"
                            : "Recycle warm pod after cooldown window"}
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
                    onChange={(e) => {
                      setCooldownSeconds(Number(e.target.value));
                      setDirty(true);
                    }}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
              )}

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">Max Call Duration (seconds)</span>
                  <input
                    type="number"
                    min={30}
                    max={14400}
                    value={maxDurationSeconds}
                    onChange={(e) => {
                      setMaxDurationSeconds(Number(e.target.value));
                      setDirty(true);
                    }}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                  <span className="mt-0.5 block text-[11px] text-slate-500">
                    Hard watchdog limit per session (30–14400s).
                  </span>
                </label>
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">Idle Timeout (seconds)</span>
                  <input
                    type="number"
                    min={10}
                    max={3600}
                    value={idleTimeoutSeconds}
                    onChange={(e) => {
                      setIdleTimeoutSeconds(Number(e.target.value));
                      setDirty(true);
                    }}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                  <span className="mt-0.5 block text-[11px] text-slate-500">
                    Pipeline inactivity timeout (10–3600s).
                  </span>
                </label>
              </div>

              <div className="space-y-2 text-xs">
                <div className="font-semibold text-slate-800">Call Observability</div>
                <p className="text-slate-500">
                  Off by default. Transcripts, tool payloads, and call recordings can contain
                  personal or payment data; they are retained according to policy and shown only to
                  operators and above.
                </p>
                {(
                  [
                    ["captureTranscripts", "Store user and assistant transcripts"],
                    ["captureToolPayloads", "Store tool-call arguments and results"],
                    ["autoRecord", "Auto-record call audio"]
                  ] as const
                ).map(([key, label]) => (
                  <label key={key} className="flex items-center gap-2 text-slate-700">
                    <input
                      type="checkbox"
                      checked={Boolean(observability[key])}
                      onChange={(e) => {
                        setObservability((prev) => ({ ...prev, [key]: e.target.checked }));
                        setDirty(true);
                      }}
                    />
                    {label}
                  </label>
                ))}
              </div>
            </div>
          )}

          {/* TAB 3: TRANSPORTS (Clean Per-Transport Accordions) */}
          {drawerTab === "transports" && (
            <div className="space-y-4 text-xs">
              <div>
                <div className="font-semibold text-slate-800">Default Transport</div>
                <div className="mt-1.5 grid grid-cols-3 gap-2">
                  {TRANSPORTS.map((t) => {
                    const active = transport === t.value;
                    return (
                      <button
                        key={t.value}
                        type="button"
                        onClick={() => {
                          setTransport(t.value);
                          setOpenTransportAccordion(t.value);
                          setDirty(true);
                        }}
                        className={`rounded-lg border px-2.5 py-2 text-xs font-medium transition ${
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
              </div>

              <div className="divide-y divide-slate-200 overflow-hidden rounded-xl border border-slate-200 bg-white">
                {/* LiveKit */}
                <div>
                  <button
                    type="button"
                    onClick={() =>
                      setOpenTransportAccordion((c) => (c === "livekit" ? "" : "livekit"))
                    }
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      LiveKit WebRTC SFU{" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({lkEnabled ? "Enabled" : "Disabled"})
                      </span>
                    </span>
                    {openTransportAccordion === "livekit" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "livekit" && (
                    <div className="space-y-3 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                        <input
                          type="checkbox"
                          checked={lkEnabled}
                          onChange={(e) => {
                            setLkEnabled(e.target.checked);
                            setDirty(true);
                          }}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Enable LiveKit SFU (uses in-cluster LiveKit unless overridden)
                      </label>
                      {lkEnabled && (
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                          <input
                            value={lkUrl}
                            onChange={(e) => {
                              setLkUrl(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="External URL (wss://my-app.livekit.cloud)"
                            className="rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                          <select
                            value={lkSecretRef}
                            onChange={(e) => {
                              setLkSecretRef(e.target.value);
                              setDirty(true);
                            }}
                            className="rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900"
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
                  )}
                </div>

                {/* SmallWebRTC */}
                <div>
                  <button
                    type="button"
                    onClick={() =>
                      setOpenTransportAccordion((c) => (c === "smallwebrtc" ? "" : "smallwebrtc"))
                    }
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      SmallWebRTC / WHIP{" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({swEnabled ? "Enabled" : "Disabled"})
                      </span>
                    </span>
                    {openTransportAccordion === "smallwebrtc" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "smallwebrtc" && (
                    <div className="space-y-2.5 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                        <input
                          type="checkbox"
                          checked={swEnabled}
                          onChange={(e) => {
                            setSwEnabled(e.target.checked);
                            setDirty(true);
                          }}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Enable Direct P2P WebRTC &amp; RFC 9725 WHIP
                      </label>
                      {swEnabled && (
                        <>
                          <div className="flex flex-wrap gap-1.5">
                            {FREE_STUN_PRESETS.map((preset) => (
                              <button
                                key={preset.label}
                                type="button"
                                onClick={() => {
                                  setSwIceJson(JSON.stringify(preset.servers, null, 2));
                                  setDirty(true);
                                }}
                                className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-600 hover:border-indigo-300 hover:text-indigo-700"
                              >
                                + {preset.label}
                              </button>
                            ))}
                          </div>
                          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                            <select
                              value={swIceProvider}
                              onChange={(e) => {
                                setSwIceProvider(e.target.value);
                                setDirty(true);
                              }}
                              className="rounded-lg border border-slate-300 bg-white py-2 pl-2.5 text-xs text-slate-900"
                            >
                              <option value="">ICE Provider: Auto-detect</option>
                              <option value="static">Static STUN / TURN</option>
                              <option value="metered">Metered.ca Open Relay</option>
                              <option value="cloudflare">Cloudflare Realtime TURN</option>
                              <option value="xirsys">Xirsys WebRTC ICE</option>
                              <option value="twilio">Twilio NTS (STUN/TURN)</option>
                              <option value="custom_url">Custom HTTPS ICE URL</option>
                            </select>
                            <select
                              value={swSecretRef}
                              onChange={(e) => {
                                setSwSecretRef(e.target.value);
                                setDirty(true);
                              }}
                              className="rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900"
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
                            onChange={(e) => {
                              setSwIceCredentialsUrl(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Optional Dynamic ICE JSON URL"
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                          <textarea
                            rows={2}
                            value={swIceJson}
                            onChange={(e) => {
                              setSwIceJson(e.target.value);
                              setDirty(true);
                            }}
                            placeholder='Optional Client ICE/TURN JSON array, e.g. [{"urls":["stun:stun.cloudflare.com:3478"]}]'
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                          <textarea
                            rows={2}
                            value={swInternalIceJson}
                            onChange={(e) => {
                              setSwInternalIceJson(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Optional Pod Internal ICE/TURN JSON array"
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                        </>
                      )}
                    </div>
                  )}
                </div>

                {/* WebSocket & Telephony */}
                <div>
                  <button
                    type="button"
                    onClick={() =>
                      setOpenTransportAccordion((c) => (c === "websocket" ? "" : "websocket"))
                    }
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      WebSocket &amp; Telephony Carriers{" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({telephonyProviders.length}/7 carriers)
                      </span>
                    </span>
                    {openTransportAccordion === "websocket" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "websocket" && (
                    <div className="space-y-2 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <p className="text-[11px] text-slate-500">
                        Allowed inbound providers for <code className="font-mono">/ws/&#123;provider&#125;</code>.
                      </p>
                      <div className="flex flex-wrap gap-1.5">
                        {ALL_TELEPHONY_PROVIDERS.map((p) => {
                          const active = telephonyProviders.includes(p.id);
                          return (
                            <button
                              key={p.id}
                              type="button"
                              onClick={() => {
                                setTelephonyProviders((prev) =>
                                  prev.includes(p.id)
                                    ? prev.filter((x) => x !== p.id)
                                    : [...prev, p.id]
                                );
                                setDirty(true);
                              }}
                              className={`rounded-md border px-2.5 py-1 text-xs font-medium transition ${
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
                  )}
                </div>

                {/* Daily */}
                <div>
                  <button
                    type="button"
                    onClick={() =>
                      setOpenTransportAccordion((c) => (c === "daily" ? "" : "daily"))
                    }
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      Daily WebRTC{" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({dailyEnabled ? "Enabled" : "Disabled"})
                      </span>
                    </span>
                    {openTransportAccordion === "daily" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "daily" && (
                    <div className="space-y-2.5 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                        <input
                          type="checkbox"
                          checked={dailyEnabled}
                          onChange={(e) => {
                            setDailyEnabled(e.target.checked);
                            setDirty(true);
                          }}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Enable Daily WebRTC rooms
                      </label>
                      {dailyEnabled && (
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                          <select
                            value={dailySecretRef}
                            onChange={(e) => {
                              setDailySecretRef(e.target.value);
                              setDirty(true);
                            }}
                            className="rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900"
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
                            onChange={(e) => {
                              setDailyApiUrl(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Optional Daily API URL"
                            className="rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                        </div>
                      )}
                    </div>
                  )}
                </div>

                {/* SIP */}
                <div>
                  <button
                    type="button"
                    onClick={() => setOpenTransportAccordion((c) => (c === "sip" ? "" : "sip"))}
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      SIP Direct (baresip){" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({sipEnabled ? "Enabled" : "Disabled"})
                      </span>
                    </span>
                    {openTransportAccordion === "sip" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "sip" && (
                    <div className="space-y-2.5 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                        <input
                          type="checkbox"
                          checked={sipEnabled}
                          onChange={(e) => {
                            setSipEnabled(e.target.checked);
                            setDirty(true);
                          }}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Enable SIP Direct
                      </label>
                      {sipEnabled && (
                        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                          <input
                            value={sipDomain}
                            onChange={(e) => {
                              setSipDomain(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Domain (sip.example.com:5060)"
                            className="rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900 sm:col-span-2"
                          />
                          <select
                            value={sipProto}
                            onChange={(e) => {
                              setSipProto(e.target.value as "udp" | "tcp" | "tls");
                              setDirty(true);
                            }}
                            className="rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900"
                          >
                            <option value="udp">UDP</option>
                            <option value="tcp">TCP</option>
                            <option value="tls">TLS</option>
                          </select>
                          <input
                            value={sipUser}
                            onChange={(e) => {
                              setSipUser(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Default SIP user (e.g. voiceplane)"
                            className="rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900 sm:col-span-3"
                          />
                          <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-600 sm:col-span-3">
                            <input
                              type="checkbox"
                              checked={sipAllowSessionOverrides}
                              onChange={(e) => {
                                setSipAllowSessionOverrides(e.target.checked);
                                setDirty(true);
                              }}
                              className="rounded border-slate-300 accent-indigo-600"
                            />
                            Allow per-session SIP domain / dial-out URI overrides from public callers
                          </label>
                        </div>
                      )}
                    </div>
                  )}
                </div>

                {/* MOQ */}
                <div>
                  <button
                    type="button"
                    onClick={() => setOpenTransportAccordion((c) => (c === "moq" ? "" : "moq"))}
                    className="flex w-full items-center justify-between px-4 py-3 text-left hover:bg-slate-50"
                  >
                    <span className="font-semibold text-slate-800">
                      MOQ (Media over QUIC){" "}
                      <span className="ml-1.5 font-normal text-slate-500">
                        ({moqEnabled ? "Enabled" : "Disabled"})
                      </span>
                    </span>
                    {openTransportAccordion === "moq" ? (
                      <ChevronDown className="h-4 w-4 text-slate-400" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-slate-400" />
                    )}
                  </button>
                  {openTransportAccordion === "moq" && (
                    <div className="space-y-2.5 border-t border-slate-100 bg-slate-50/60 px-4 py-3.5">
                      <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                        <input
                          type="checkbox"
                          checked={moqEnabled}
                          onChange={(e) => {
                            setMoqEnabled(e.target.checked);
                            setDirty(true);
                          }}
                          className="rounded border-slate-300 accent-indigo-600"
                        />
                        Enable MOQ relay streaming
                      </label>
                      {moqEnabled && (
                        <div className="space-y-2">
                          <input
                            value={moqRelayUrl}
                            onChange={(e) => {
                              setMoqRelayUrl(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Client Relay URL (https://relay.example.com/moq)"
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                          <input
                            value={moqInternalRelayUrl}
                            onChange={(e) => {
                              setMoqInternalRelayUrl(e.target.value);
                              setDirty(true);
                            }}
                            placeholder="Pod Internal Relay URL (optional)"
                            className="w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                          />
                          <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-600">
                            <input
                              type="checkbox"
                              checked={moqVerifySsl}
                              onChange={(e) => {
                                setMoqVerifySsl(e.target.checked);
                                setDirty(true);
                              }}
                              className="rounded border-slate-300 accent-indigo-600"
                            />
                            Verify TLS certificate on MOQ relay
                          </label>
                          <label className="flex cursor-pointer items-center gap-2 text-xs text-slate-600">
                            <input
                              type="checkbox"
                              checked={moqAllowSessionOverrides}
                              onChange={(e) => {
                                setMoqAllowSessionOverrides(e.target.checked);
                                setDirty(true);
                              }}
                              className="rounded border-slate-300 accent-indigo-600"
                            />
                            Allow per-session MOQ relay URL overrides from public callers
                          </label>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>

              {/* Call transfers requested by browsers holding only a session token. */}
              <div className="rounded-xl border border-slate-200 bg-white px-4 py-3.5">
                <label htmlFor="transfer-allowlist" className="font-semibold text-slate-800">
                  Call transfer allowlist{" "}
                  <span className="ml-1.5 font-normal text-slate-500">
                    ({transferAllowlistPreview.entries.length} entries
                    {transferAllowlistPreview.errors.length > 0
                      ? ` · ${transferAllowlistPreview.errors.length} invalid`
                      : ""}
                    )
                  </span>
                </label>
                <p className="mt-1 text-[11px] text-slate-500">
                  Targets a caller&apos;s browser (session token only) may transfer the call to.
                  One per line: an E.164 number, <code className="font-mono">tel:</code> URI,
                  extension, <code className="font-mono">sip:</code> URI, or a prefix ending in{" "}
                  <code className="font-mono">*</code> (e.g.{" "}
                  <code className="font-mono">+1800*</code>). Empty blocks all session-token
                  transfers; API keys and dashboard users are not limited by this list.
                </p>
                <textarea
                  id="transfer-allowlist"
                  value={transferAllowlistText}
                  onChange={(e) => {
                    setTransferAllowlistText(e.target.value);
                    setDirty(true);
                  }}
                  rows={4}
                  spellCheck={false}
                  placeholder={"+18005550100\nsip:support@pbx.example.com\n+1800*"}
                  className="mt-2 w-full rounded-lg border border-slate-200 px-3 py-2 font-mono text-xs focus:border-indigo-500 focus:outline-none focus:ring-1 focus:ring-indigo-500"
                />
                {transferAllowlistPreview.errors.length > 0 && (
                  <ul className="mt-1.5 space-y-0.5 text-[11px] text-rose-600">
                    {transferAllowlistPreview.errors.map((err) => (
                      <li key={err}>{err}</li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          )}

          {/* TAB 4: SECRETS & ENV */}
          {drawerTab === "secrets" && (
            <div className="space-y-5">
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
                onChange={(next) => {
                  setSelectedSecrets(next);
                  setDirty(true);
                }}
                helperText="Queries live Kubernetes secrets in this organization (including External Secrets / kubectl secrets)."
              />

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
                onChange={(next) => {
                  setSelectedPullSecrets(next);
                  setDirty(true);
                }}
              />

              <KeyValueEditor
                label="Environment Variables"
                rows={envRows}
                onChange={(next) => {
                  setEnvRows(next);
                  setDirty(true);
                }}
                keyPlaceholder="OPENAI_MODEL"
                valuePlaceholder="gpt-4o-mini"
                addLabel="Add Variable"
              />
            </div>
          )}
        </form>
      </SlideOverDrawer>

      {/* Unsaved Changes Confirmation */}
      <ConfirmDialog
        open={confirmDiscard}
        title="Discard unsaved agent changes?"
        description="You have unsaved edits to this agent configuration or bot.py source code."
        confirmLabel="Discard Changes"
        onConfirm={() => {
          setConfirmDiscard(false);
          closeDrawerNow();
        }}
        onCancel={() => setConfirmDiscard(false)}
      />

      {/* Template Overwrite Confirmation */}
      <ConfirmDialog
        open={Boolean(pendingTemplateId)}
        title="Replace current bot.py code?"
        description="Loading a template will overwrite your current edits in the Python code editor."
        confirmLabel="Load Template"
        tone="primary"
        onConfirm={() => {
          if (pendingTemplateId) applyTemplate(pendingTemplateId);
          setPendingTemplateId(null);
        }}
        onCancel={() => setPendingTemplateId(null)}
      />

      {/* Delete Confirmation Modal */}
      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete agent '${deleteTarget?.name}'?`}
        description={`This deletes the VoiceAgent CRD in namespace '${deleteTarget?.namespace}' and terminates its managed pod pool.`}
        confirmLabel="Delete Agent"
        busy={busy}
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />

      {/* Revision History, Rollback & Canary Drawer */}
      <AgentRevisionsDrawer
        agent={
          revisionsAgent
            ? agents.find(
                (a) => a.name === revisionsAgent.name && a.namespace === revisionsAgent.namespace
              ) || revisionsAgent
            : null
        }
        canOperate={canOperate}
        onClose={() => setRevisionsAgent(null)}
        onChanged={onRefresh}
      />
    </div>
  );
}
