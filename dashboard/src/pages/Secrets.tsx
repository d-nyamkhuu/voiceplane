import React, { useCallback, useEffect, useState } from "react";
import {
  CheckCircle2,
  Container,
  Cpu,
  ExternalLink,
  Eye,
  EyeOff,
  Globe,
  KeyRound,
  Layers,
  Mic,
  Pencil,
  Plus,
  Radio,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  Volume2,
  Zap
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type AgentResponse,
  type ProviderDiscoverModelsResponse,
  type ProviderPreset,
  type SecretSetSummary
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  ConfirmDialog,
  KeyValueEditor,
  ScopeGuardBanner,
  SlideOverDrawer,
  type KeyValueRow,
  type OrgOption
} from "../components/ui";

interface Props {
  secrets: SecretSetSummary[];
  agents: AgentResponse[];
  organizations: OrgOption[];
  canOperate: boolean;
  onSwitchOrg: (ns: string) => void;
  onRefresh: () => void;
}

const CATEGORY_STYLE: Record<
  string,
  { icon: React.ComponentType<{ className?: string }>; wrap: string }
> = {
  llm: { icon: Cpu, wrap: "bg-indigo-50 text-indigo-600" },
  realtime: { icon: Zap, wrap: "bg-violet-50 text-violet-600" },
  stt: { icon: Mic, wrap: "bg-sky-50 text-sky-600" },
  tts: { icon: Volume2, wrap: "bg-emerald-50 text-emerald-600" },
  avatar: { icon: Sparkles, wrap: "bg-amber-50 text-amber-600" },
  transport: { icon: Radio, wrap: "bg-slate-100 text-slate-700" }
};

export function Secrets({
  secrets,
  agents,
  organizations,
  canOperate,
  onSwitchOrg,
  onRefresh
}: Props) {
  const toast = useToast();
  const activeNamespace = getActiveNamespace();
  const isAllOrgs = activeNamespace === "*";
  const targetNs = activeNamespace;
  const scopedAgents = agents.filter((a) => a.namespace === targetNs);

  const [mode, setMode] = useState<"providers" | "raw" | "pull">("providers");
  const [category, setCategory] = useState<string>("all");
  const [providerQuery, setProviderQuery] = useState("");
  const [configuredOnly, setConfiguredOnly] = useState(false);
  const [providers, setProviders] = useState<ProviderPreset[]>([]);
  const [activeProvider, setActiveProvider] = useState<ProviderPreset | null>(null);
  const [secretSetMode, setSecretSetMode] = useState<"existing" | "new">("new");
  const [secretSetName, setSecretSetName] = useState("ai-provider-secrets");
  const [secretValues, setSecretValues] = useState<Record<string, string>>({});
  const [showKeyMap, setShowKeyMap] = useState<Record<string, boolean>>({});
  const [configValues, setConfigValues] = useState<Record<string, string>>({});
  const [attachAgent, setAttachAgent] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discovery, setDiscovery] = useState<ProviderDiscoverModelsResponse | null>(null);

  // Raw secret drawer (Create or Rotate/Edit)
  const [rawDrawerOpen, setRawDrawerOpen] = useState(false);
  const [rawEditing, setRawEditing] = useState(false);
  const [rawName, setRawName] = useState("");
  const [rawRows, setRawRows] = useState<KeyValueRow[]>([
    { key: "OPENAI_API_KEY", value: "" },
    { key: "DEEPGRAM_API_KEY", value: "" }
  ]);

  // Image Pull Secret drawer
  const [pullDrawerOpen, setPullDrawerOpen] = useState(false);
  const [pullName, setPullName] = useState("regcred");
  const [pullServer, setPullServer] = useState("https://index.docker.io/v1/");
  const [pullUsername, setPullUsername] = useState("");
  const [pullPassword, setPullPassword] = useState("");

  const [deleteTarget, setDeleteTarget] = useState<SecretSetSummary | null>(null);
  const [busy, setBusy] = useState(false);

  const rawSecrets = secrets.filter((s) => s.type !== "kubernetes.io/dockerconfigjson");
  const scopedRawSecrets = rawSecrets.filter((s) => s.namespace === targetNs);
  const pullSecrets = secrets.filter((s) => s.type === "kubernetes.io/dockerconfigjson");

  const getAgentsUsingSecret = (s: SecretSetSummary) =>
    agents.filter(
      (a) =>
        a.namespace === s.namespace &&
        ((a.spec.secretRefs || []).includes(s.name) ||
          (a.spec.imagePullSecrets || []).includes(s.name))
    );

  const secretsSignature = secrets
    .map((s) => `${s.namespace}/${s.name}:${s.keys.join(",")}`)
    .join("|");

  const loadProviders = useCallback(async (signal?: AbortSignal) => {
    try {
      const list = await api.listProviders(signal);
      if (!signal?.aborted) setProviders(list);
    } catch (err) {
      if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) return;
      setError(`Failed to load AI provider catalog: ${formatApiError(err)}`);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void api
      .listProviders(controller.signal)
      .then((list) => {
        if (!controller.signal.aborted) setProviders(list);
      })
      .catch((err) => {
        if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) {
          return;
        }
        setError(`Failed to load AI provider catalog: ${formatApiError(err)}`);
      });
    return () => controller.abort();
  }, [secretsSignature]);

  function openProvider(p: ProviderPreset) {
    if (isAllOrgs) return;
    setActiveProvider(p);
    setError(null);
    setDiscovery(null);
    setShowKeyMap({});
    if (scopedRawSecrets.length > 0) {
      setSecretSetMode("existing");
      setSecretSetName(scopedRawSecrets[0].name);
    } else {
      setSecretSetMode("new");
      setSecretSetName("ai-provider-secrets");
    }
    const initSecrets: Record<string, string> = {};
    for (const f of p.secretFields) initSecrets[f.envVar] = "";
    const initConfigs: Record<string, string> = {};
    for (const f of p.configFields) initConfigs[f.envVar] = f.default;
    setSecretValues(initSecrets);
    setConfigValues(initConfigs);
    setAttachAgent(scopedAgents[0]?.name || "");
  }

  function openRawCreate() {
    setError(null);
    setRawEditing(false);
    setRawName("");
    setRawRows([
      { key: "OPENAI_API_KEY", value: "" },
      { key: "DEEPGRAM_API_KEY", value: "" }
    ]);
    setRawDrawerOpen(true);
  }

  function openRawEdit(s: SecretSetSummary) {
    if (isAllOrgs) return;
    setError(null);
    setRawEditing(true);
    setRawName(s.name);
    setRawRows(
      s.keys.length > 0 ? s.keys.map((k) => ({ key: k, value: "" })) : [{ key: "", value: "" }]
    );
    setRawDrawerOpen(true);
  }

  async function handleDiscoverModels() {
    if (!activeProvider || isAllOrgs) return;
    setDiscoverBusy(true);
    setDiscovery(null);
    try {
      const primaryKeyEnv = activeProvider.secretFields[0]?.envVar;
      const apiKey = primaryKeyEnv ? secretValues[primaryKeyEnv] : undefined;
      const baseUrlEnv = activeProvider.baseUrlEnvVar || undefined;
      const baseUrl = baseUrlEnv ? configValues[baseUrlEnv] : undefined;
      const res = await api.discoverProviderModels(
        activeProvider.id,
        {
          apiKey: apiKey || undefined,
          baseUrl: baseUrl || undefined,
          secretSetName: secretSetName.trim() || undefined
        },
        targetNs
      );
      setDiscovery(res);
      if (res.ok && res.models.length > 0) {
        const modelField = activeProvider.configFields.find((cf) => cf.kind === "model");
        if (modelField && !configValues[modelField.envVar]) {
          setConfigValues((prev) => ({ ...prev, [modelField.envVar]: res.models[0].id }));
        }
      }
    } catch (err) {
      setDiscovery({
        providerId: activeProvider.id,
        endpoint: activeProvider.defaultBaseUrl || "",
        ok: false,
        latencyMs: 0,
        models: [],
        error: formatApiError(err)
      });
    } finally {
      setDiscoverBusy(false);
    }
  }

  async function handleSaveProvider(e: React.FormEvent) {
    e.preventDefault();
    if (!activeProvider || isAllOrgs) return;
    const chosenSet = secretSetName.trim() || "ai-provider-secrets";
    const hasSecretInput = Object.values(secretValues).some((v) => v.trim().length > 0);
    const hasConfigInput = Object.values(configValues).some((v) => v.trim().length > 0);
    if (secretSetMode === "new" && !hasSecretInput && !hasConfigInput) {
      setError(
        "Enter at least one credential value to create a new secret set, or select an existing secret set to attach."
      );
      return;
    }
    if (secretSetMode === "existing" && !hasSecretInput && !hasConfigInput && !attachAgent) {
      setError("Enter a new key value to rotate, or choose an agent below to attach this secret set.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await api.configureProvider(
        {
          secretSetName: chosenSet,
          secrets: secretValues,
          attachToAgent: attachAgent || null,
          agentEnv: configValues
        },
        targetNs
      );
      let attachedName = res.attachedAgent;
      // Fallback only for older gateways that did not bind an existing secret set server-side;
      // never run after configureProvider already attached the agent, or it would clobber agentEnv/secretDigests.
      if (!res.attachedAgent && attachAgent && secretSetMode === "existing") {
        const targetAgent = scopedAgents.find((a) => a.name === attachAgent);
        if (targetAgent && !(targetAgent.spec.secretRefs || []).includes(chosenSet)) {
          await api.upsertAgent(
            targetAgent.name,
            {
              ...targetAgent.spec,
              secretRefs: [...(targetAgent.spec.secretRefs || []), chosenSet]
            },
            targetNs,
            {
              note: `Attached secret set '${chosenSet}'`,
              ...(targetAgent.generation != null
                ? { expectedGeneration: targetAgent.generation }
                : {})
            }
          );
          attachedName = targetAgent.name;
        }
      }
      toast.success(
        hasSecretInput
          ? `Saved ${activeProvider.name} credentials`
          : `Attached '${chosenSet}'`,
        `Secret '${chosenSet}' in '${targetNs}'${
          attachedName ? ` · bound to '${attachedName}'` : ""
        }`
      );
      setActiveProvider(null);
      await loadProviders();
      onRefresh();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateRaw(e: React.FormEvent) {
    e.preventDefault();
    if (isAllOrgs) return;
    const data: Record<string, string> = {};
    for (const row of rawRows) {
      const k = row.key.trim();
      if (k && row.value) data[k] = row.value;
    }
    if (Object.keys(data).length === 0) {
      setError("Enter at least one key and non-empty value to save.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.upsertSecret(rawName.trim(), data, targetNs);
      toast.success(
        rawEditing ? `Updated Secret '${rawName.trim()}'` : `Created Secret '${rawName.trim()}'`,
        `Saved ${Object.keys(data).length} key(s) in '${targetNs}'.`
      );
      setRawName("");
      setRawRows([{ key: "", value: "" }]);
      setRawDrawerOpen(false);
      onRefresh();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreatePullSecret(e: React.FormEvent) {
    e.preventDefault();
    if (isAllOrgs) return;
    setBusy(true);
    setError(null);
    try {
      await api.upsertImagePullSecret(
        {
          name: pullName.trim(),
          server: pullServer.trim(),
          username: pullUsername.trim(),
          password: pullPassword
        },
        targetNs
      );
      toast.success(`Saved Image Pull Secret '${pullName.trim()}'`, `Registry ${pullServer.trim()}`);
      setPullUsername("");
      setPullPassword("");
      setPullDrawerOpen(false);
      onRefresh();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDeleteSecret() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteSecret(deleteTarget.name, deleteTarget.namespace);
      toast.success(`Deleted Secret '${deleteTarget.name}'`, `Namespace ${deleteTarget.namespace}`);
      setDeleteTarget(null);
      onRefresh();
    } catch (err) {
      toast.error("Failed to delete secret", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const filteredProviders = providers.filter((p) => {
    if (category !== "all" && p.category !== category) return false;
    if (configuredOnly && !p.configured) return false;
    const q = providerQuery.trim().toLowerCase();
    if (!q) return true;
    return (
      p.name.toLowerCase().includes(q) ||
      p.id.toLowerCase().includes(q) ||
      p.description.toLowerCase().includes(q) ||
      p.secretFields.some((f) => f.envVar.toLowerCase().includes(q)) ||
      p.configFields.some((f) => f.envVar.toLowerCase().includes(q))
    );
  });

  const catCount = (cat: string) =>
    cat === "all" ? providers.length : providers.filter((p) => p.category === cat).length;

  const deleteUsers = deleteTarget ? getAgentsUsingSecret(deleteTarget) : [];

  return (
    <div className="space-y-6">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to configure AI providers, Kubernetes Secrets, or Registry Pull Secrets."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">
            AI Providers &amp; Secrets
          </h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Configure cloud or on-prem LLM, STT, TTS, and registry credentials in namespace-isolated
            Kubernetes Secrets.
          </p>
        </div>

        {canOperate && (
          <div className="flex shrink-0 items-center gap-2">
            {mode === "pull" ? (
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setPullDrawerOpen(true);
                }}
                disabled={isAllOrgs}
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Plus className="h-4 w-4" /> Add Image Pull Secret
              </button>
            ) : (
              <button
                type="button"
                onClick={openRawCreate}
                disabled={isAllOrgs}
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Plus className="h-4 w-4" /> New Secret Set
              </button>
            )}
          </div>
        )}
      </div>

      {/* Segmented Top Tabs */}
      <div className="inline-flex flex-wrap rounded-xl border border-slate-200 bg-white p-1 text-xs shadow-2xs">
        <button
          type="button"
          onClick={() => setMode("providers")}
          className={`whitespace-nowrap rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "providers"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          AI Provider Presets
        </button>
        <button
          type="button"
          onClick={() => setMode("raw")}
          className={`whitespace-nowrap rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "raw"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          Raw Secret Sets ({rawSecrets.length})
        </button>
        <button
          type="button"
          onClick={() => setMode("pull")}
          className={`whitespace-nowrap rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "pull"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          Image Pull Secrets ({pullSecrets.length})
        </button>
      </div>

      {error && !activeProvider && !rawDrawerOpen && !pullDrawerOpen && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {mode === "providers" && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="relative w-full max-w-sm">
              <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <input
                value={providerQuery}
                onChange={(e) => setProviderQuery(e.target.value)}
                placeholder={`Search ${providers.length} AI providers or env vars...`}
                className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
              />
            </div>
            <label className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 shadow-2xs">
              <input
                type="checkbox"
                checked={configuredOnly}
                onChange={(e) => setConfiguredOnly(e.target.checked)}
                className="rounded border-slate-300 accent-indigo-600"
              />
              Configured only ({providers.filter((p) => p.configured).length})
            </label>
          </div>

          <div className="flex flex-wrap gap-2">
            {[
              { id: "all", label: "All" },
              { id: "llm", label: "LLM" },
              { id: "realtime", label: "Realtime (S2S)" },
              { id: "stt", label: "STT" },
              { id: "tts", label: "TTS" },
              { id: "avatar", label: "Avatar & Memory" },
              { id: "transport", label: "Transport & Telephony" }
            ].map((c) => (
              <button
                key={c.id}
                type="button"
                onClick={() => setCategory(c.id)}
                className={`whitespace-nowrap rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
                  category === c.id
                    ? "border-indigo-600 bg-indigo-600 text-white shadow-2xs"
                    : "border-slate-200 bg-white text-slate-600 hover:border-slate-300 hover:text-slate-900"
                }`}
              >
                {c.label} <span className="ml-1 opacity-75">({catCount(c.id)})</span>
              </button>
            ))}
          </div>

          {filteredProviders.length === 0 ? (
            <div className="rounded-xl border border-dashed border-slate-300 bg-white p-10 text-center text-xs text-slate-500">
              No AI providers match your search filter.
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
              {filteredProviders.map((p) => {
                const catStyle = CATEGORY_STYLE[p.category] ?? CATEGORY_STYLE.llm;
                const CatIcon = catStyle.icon;
                return (
                  <div
                    key={p.id}
                    className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs transition hover:border-slate-300"
                  >
                    <div>
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-2.5">
                          <div
                            className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ${catStyle.wrap}`}
                          >
                            <CatIcon className="h-4 w-4" />
                          </div>
                          <span className="truncate text-sm font-semibold text-slate-900">
                            {p.name}
                          </span>
                        </div>
                        {p.configured ? (
                          <StatusBadge status="Configured" />
                        ) : (
                          <span className="shrink-0 whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-500 uppercase">
                            {p.category}
                          </span>
                        )}
                      </div>

                      <div className="mt-3 flex flex-wrap gap-1.5">
                        {p.secretFields.map((f) => (
                          <span
                            key={f.envVar}
                            className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                          >
                            {f.envVar}
                          </span>
                        ))}
                        {p.baseUrlEnvVar && (
                          <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600">
                            <Globe className="h-3 w-3 text-slate-400" /> Custom URL
                          </span>
                        )}
                      </div>

                      <p className="mt-2.5 text-xs leading-relaxed text-slate-500">
                        {p.description}
                      </p>
                    </div>

                    {canOperate && (
                      <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
                        <a
                          href={p.docsUrl}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex min-h-[28px] items-center gap-1 rounded-md px-2 text-xs font-medium text-slate-500 transition hover:bg-slate-100 hover:text-indigo-600"
                        >
                          Docs <ExternalLink className="h-3 w-3" />
                        </a>
                        <button
                          type="button"
                          onClick={() => openProvider(p)}
                          disabled={isAllOrgs}
                          title={
                            isAllOrgs
                              ? "Select a specific organization to configure providers"
                              : undefined
                          }
                          className="rounded-lg border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-semibold text-slate-700 transition hover:border-indigo-300 hover:bg-indigo-50/40 hover:text-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          {p.configured ? "Configure" : "Set Up"}
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {mode === "raw" && (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {rawSecrets.length === 0 ? (
            <div className="col-span-full rounded-xl border border-dashed border-slate-300 bg-white p-10 text-center text-xs text-slate-500">
              No managed Kubernetes Secret Sets found in this scope yet.
            </div>
          ) : (
            rawSecrets.map((s) => {
              const usedBy = getAgentsUsingSecret(s);
              return (
                <div
                  key={`${s.namespace}/${s.name}`}
                  className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2">
                        <KeyRound className="h-4 w-4 shrink-0 text-indigo-600" />
                        <span className="truncate font-mono text-sm font-semibold text-slate-900">
                          {s.name}
                        </span>
                        {s.managed === false && (
                          <span className="whitespace-nowrap rounded-md border border-slate-200 bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold text-slate-600 uppercase">
                            External
                          </span>
                        )}
                        {isAllOrgs && (
                          <span className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                            {s.namespace}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 text-[11px] text-slate-500">{s.type}</div>
                      <div className="mt-2.5 flex flex-wrap gap-1.5">
                        {s.keys.map((k) => (
                          <span
                            key={k}
                            className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                          >
                            {k}
                          </span>
                        ))}
                      </div>
                    </div>
                    {canOperate && (
                      <div className="flex shrink-0 items-center gap-1">
                        {!isAllOrgs && s.managed !== false && (
                          <button
                            type="button"
                            onClick={() => openRawEdit(s)}
                            aria-label={`Edit secret ${s.name}`}
                            className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 hover:border-indigo-300 hover:text-indigo-600"
                            title="Rotate / add keys"
                          >
                            <Pencil className="h-3.5 w-3.5" />
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => setDeleteTarget(s)}
                          aria-label={`Delete secret ${s.name}`}
                          className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                          title="Delete secret"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    )}
                  </div>

                  {usedBy.length > 0 && (
                    <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-2.5 text-[11px] text-slate-500">
                      <Layers className="h-3.5 w-3.5 text-slate-400" />
                      <span>Used by:</span>
                      {usedBy.map((a) => (
                        <span
                          key={a.name}
                          className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono font-medium text-indigo-700"
                        >
                          {a.name}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}

      {mode === "pull" && (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {pullSecrets.length === 0 ? (
            <div className="col-span-full rounded-xl border border-dashed border-slate-300 bg-white p-10 text-center text-xs text-slate-500">
              No Docker Registry Image Pull Secrets configured yet. Click{" "}
              <strong>Add Image Pull Secret</strong> to pull private agent images.
            </div>
          ) : (
            pullSecrets.map((s) => {
              const usedBy = getAgentsUsingSecret(s);
              return (
                <div
                  key={`${s.namespace}/${s.name}`}
                  className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <Container className="h-4 w-4 text-indigo-600" />
                        <span className="font-mono text-sm font-semibold text-slate-900">
                          {s.name}
                        </span>
                        {isAllOrgs && (
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                            {s.namespace}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 font-mono text-[11px] text-slate-500">{s.type}</div>
                    </div>
                    {canOperate && (
                      <button
                        type="button"
                        onClick={() => setDeleteTarget(s)}
                        aria-label={`Delete pull secret ${s.name}`}
                        className="flex h-8 w-8 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                        title="Delete pull secret"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                  {usedBy.length > 0 && (
                    <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-2.5 text-[11px] text-slate-500">
                      <Layers className="h-3.5 w-3.5 text-slate-400" />
                      <span>Used by:</span>
                      {usedBy.map((a) => (
                        <span
                          key={a.name}
                          className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono font-medium text-indigo-700"
                        >
                          {a.name}
                        </span>
                      ))}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}

      {/* Configure AI Provider Slide-Over Drawer */}
      <SlideOverDrawer
        open={Boolean(activeProvider)}
        title={activeProvider ? `Configure ${activeProvider.name}` : ""}
        subtitle={`Namespace: ${targetNs}`}
        onClose={() => setActiveProvider(null)}
        footer={
          <>
            <button
              type="button"
              onClick={() => setActiveProvider(null)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="provider-config-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy
                ? "Saving..."
                : secretSetMode === "existing" &&
                    !Object.values(secretValues).some((v) => v.trim().length > 0) &&
                    attachAgent
                  ? "Attach Secret Set"
                  : "Save Secret"}
            </button>
          </>
        }
      >
        {activeProvider && (
          <form id="provider-config-form" onSubmit={handleSaveProvider} className="space-y-4">
            {error && (
              <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
                {error}
              </div>
            )}
            <div className="space-y-2 text-xs">
              <label className="block">
                <span className="font-semibold text-slate-800">Target Secret Set</span>
                {scopedRawSecrets.length > 0 ? (
                  <select
                    value={secretSetMode === "new" ? "__new__" : secretSetName}
                    onChange={(e) => {
                      if (e.target.value === "__new__") {
                        setSecretSetMode("new");
                        setSecretSetName("ai-provider-secrets");
                      } else {
                        setSecretSetMode("existing");
                        setSecretSetName(e.target.value);
                      }
                    }}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 font-mono text-xs text-slate-900"
                  >
                    {scopedRawSecrets.map((s) => (
                      <option key={s.name} value={s.name}>
                        {s.name} ({s.keys.length} key{s.keys.length === 1 ? "" : "s"})
                      </option>
                    ))}
                    <option value="__new__">+ Create new secret set...</option>
                  </select>
                ) : null}
              </label>
              {(scopedRawSecrets.length === 0 || secretSetMode === "new") && (
                <input
                  value={secretSetName}
                  onChange={(e) => setSecretSetName(e.target.value)}
                  placeholder="ai-provider-secrets"
                  required
                  className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
              )}
            </div>

            {activeProvider.secretFields.map((f) => {
              const revealed = Boolean(showKeyMap[f.envVar]);
              return (
                <div key={f.envVar} className="space-y-1.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-slate-800">
                      {f.label}{" "}
                      <code className="rounded bg-slate-100 px-1 py-0.5 font-normal text-slate-600">
                        {f.envVar}
                      </code>
                    </span>
                    {f.configured && <StatusBadge status="Configured" />}
                  </div>
                  <div className="relative">
                    <input
                      type={revealed ? "text" : "password"}
                      placeholder={
                        f.configured || secretSetMode === "existing"
                          ? "•••••••••••••••• (leave blank to keep existing)"
                          : f.placeholder
                      }
                      value={secretValues[f.envVar] || ""}
                      onChange={(e) =>
                        setSecretValues((prev) => ({ ...prev, [f.envVar]: e.target.value }))
                      }
                      className="w-full rounded-lg border border-slate-300 bg-white py-2 pr-10 pl-3 font-mono text-xs text-slate-900"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        setShowKeyMap((prev) => ({ ...prev, [f.envVar]: !revealed }))
                      }
                      aria-label={revealed ? `Hide ${f.label}` : `Show ${f.label}`}
                      className="absolute top-1/2 right-2 flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                    >
                      {revealed ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                    </button>
                  </div>
                </div>
              );
            })}

            {activeProvider.configFields.map((cf) => {
              const isModelField = cf.kind === "model";
              return (
                <div key={cf.envVar} className="space-y-1.5 text-xs">
                  <span className="block font-semibold text-slate-800">
                    {cf.label}{" "}
                    <code className="rounded bg-slate-100 px-1 py-0.5 font-normal text-slate-600">
                      {cf.envVar}
                    </code>
                  </span>
                  <div className="flex gap-2">
                    <input
                      placeholder={cf.placeholder || cf.default}
                      value={configValues[cf.envVar] || ""}
                      onChange={(e) =>
                        setConfigValues((prev) => ({ ...prev, [cf.envVar]: e.target.value }))
                      }
                      className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                    />
                    {isModelField && activeProvider.supportsModelDiscovery && (
                      <button
                        type="button"
                        onClick={() => void handleDiscoverModels()}
                        disabled={discoverBusy}
                        className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border border-indigo-300 bg-indigo-50/50 px-3 py-2 text-xs font-semibold text-indigo-700 hover:bg-indigo-50 disabled:opacity-50"
                      >
                        <RefreshCw
                          className={`h-3.5 w-3.5 ${discoverBusy ? "animate-spin" : ""}`}
                        />
                        {discoverBusy ? "Fetching..." : "Fetch Live Models"}
                      </button>
                    )}
                  </div>

                  {isModelField && discovery && (
                    <div
                      className={`rounded-lg border px-3 py-2 text-xs ${
                        discovery.ok
                          ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                          : "border-rose-200 bg-rose-50 text-rose-700"
                      }`}
                    >
                      {discovery.ok ? (
                        <div className="flex items-center gap-1.5 font-medium">
                          <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600" />
                          Connected in {discovery.latencyMs}ms · {discovery.models.length} models
                          found
                        </div>
                      ) : (
                        <div>
                          Discovery failed ({discovery.endpoint}): {discovery.error}
                        </div>
                      )}
                    </div>
                  )}

                  {isModelField && discovery?.models && discovery.models.length > 0 && (
                    <label className="block pt-1">
                      <span className="font-semibold text-slate-800">Discovered Model</span>
                      <select
                        value={configValues[cf.envVar] || ""}
                        onChange={(e) =>
                          setConfigValues((prev) => ({ ...prev, [cf.envVar]: e.target.value }))
                        }
                        className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 font-mono text-xs text-slate-900"
                      >
                        <option value="">— Select discovered model/voice —</option>
                        {discovery.models.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.label && m.label !== m.id ? `${m.label} (${m.id})` : m.id}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}
                </div>
              );
            })}

            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Bind to Agent</span>
              <select
                value={attachAgent}
                onChange={(e) => setAttachAgent(e.target.value)}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900"
              >
                <option value="">Save secret only (do not modify agents)</option>
                {scopedAgents.map((a) => (
                  <option key={`${a.namespace}/${a.name}`} value={a.name}>
                    {a.name} — rolling update
                  </option>
                ))}
              </select>
            </label>
          </form>
        )}
      </SlideOverDrawer>

      {/* Raw Secret Set Slide-Over Drawer (Create or Rotate) */}
      <SlideOverDrawer
        open={rawDrawerOpen}
        title={rawEditing ? `Rotate / Add Keys · ${rawName}` : "Create Secret Set"}
        subtitle={`Namespace: ${targetNs}${rawEditing ? " · Only non-empty values are overwritten" : ""}`}
        onClose={() => setRawDrawerOpen(false)}
        footer={
          <>
            <button
              type="button"
              onClick={() => setRawDrawerOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="raw-secret-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Secret Set"}
            </button>
          </>
        }
      >
        <form id="raw-secret-form" onSubmit={handleCreateRaw} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Secret Set Name</span>
            <input
              value={rawName}
              onChange={(e) => setRawName(e.target.value)}
              disabled={rawEditing}
              placeholder="e.g. ai-provider-secrets"
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 disabled:bg-slate-100 disabled:text-slate-500"
            />
          </label>
          <KeyValueEditor
            label="Secret Key-Value Pairs"
            rows={rawRows}
            onChange={setRawRows}
            keyPlaceholder="OPENAI_API_KEY"
            valuePlaceholder={rawEditing ? "Enter new value to rotate..." : "sk-..."}
            maskValues
            addLabel="Add Secret Key"
          />
        </form>
      </SlideOverDrawer>

      {/* Image Pull Secret Slide-Over Drawer */}
      <SlideOverDrawer
        open={pullDrawerOpen}
        title="Add Image Pull Secret"
        subtitle={`Namespace: ${targetNs} · kubernetes.io/dockerconfigjson`}
        onClose={() => setPullDrawerOpen(false)}
        footer={
          <>
            <button
              type="button"
              onClick={() => setPullDrawerOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="pull-secret-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Registry Secret"}
            </button>
          </>
        }
      >
        <form id="pull-secret-form" onSubmit={handleCreatePullSecret} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Secret Name</span>
            <input
              value={pullName}
              onChange={(e) => setPullName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Registry Server</span>
            <input
              value={pullServer}
              onChange={(e) => setPullServer(e.target.value)}
              placeholder="ghcr.io"
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Username</span>
            <input
              value={pullUsername}
              onChange={(e) => setPullUsername(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Password / Access Token</span>
            <input
              type="password"
              value={pullPassword}
              onChange={(e) => setPullPassword(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>
        </form>
      </SlideOverDrawer>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete secret '${deleteTarget?.name}'?`}
        description={`This removes Kubernetes Secret '${deleteTarget?.name}' from namespace '${deleteTarget?.namespace}'.`}
        warning={
          deleteUsers.length > 0
            ? `Currently mounted by ${deleteUsers.length} agent(s): ${deleteUsers.map((a) => a.name).join(", ")}. New pods may fail to start.`
            : undefined
        }
        confirmLabel="Delete Secret"
        busy={busy}
        onConfirm={() => void confirmDeleteSecret()}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
