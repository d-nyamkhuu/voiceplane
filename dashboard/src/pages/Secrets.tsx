import React, { useCallback, useEffect, useState } from "react";
import {
  CheckCircle2,
  Container,
  ExternalLink,
  Eye,
  EyeOff,
  Globe,
  KeyRound,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Trash2
} from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type ProviderDiscoverModelsResponse,
  type ProviderPreset,
  type SecretSetSummary
} from "../api/client";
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

export function Secrets({
  secrets,
  agents,
  organizations,
  canOperate,
  onSwitchOrg,
  onRefresh
}: Props) {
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
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discovery, setDiscovery] = useState<ProviderDiscoverModelsResponse | null>(null);

  // Raw secret drawer
  const [rawDrawerOpen, setRawDrawerOpen] = useState(false);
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

  const loadProviders = useCallback(async () => {
    try {
      setProviders(await api.listProviders());
    } catch {
      // handled in parent
    }
  }, []);

  useEffect(() => {
    loadProviders();
  }, [loadProviders, secrets]);

  function openProvider(p: ProviderPreset) {
    if (isAllOrgs) return;
    setActiveProvider(p);
    setNotice(null);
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
        error: String(err)
      });
    } finally {
      setDiscoverBusy(false);
    }
  }

  async function handleSaveProvider(e: React.FormEvent) {
    e.preventDefault();
    if (!activeProvider || isAllOrgs) return;
    setBusy(true);
    setNotice(null);
    setError(null);
    try {
      const res = await api.configureProvider(
        {
          secretSetName: secretSetName.trim() || "ai-provider-secrets",
          secrets: secretValues,
          attachToAgent: attachAgent || null,
          agentEnv: configValues
        },
        targetNs
      );
      setNotice(
        `Saved ${activeProvider.name} credentials to Secret '${secretSetName}' in '${targetNs}'` +
          (res.attachedAgent ? ` and rolled out '${res.attachedAgent}' (rev:${res.newRevision}).` : ".")
      );
      setActiveProvider(null);
      await loadProviders();
      onRefresh();
    } catch (err) {
      setError(String(err));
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
      if (k) data[k] = row.value;
    }
    if (Object.keys(data).length === 0) {
      setError("Add at least one key-value pair before saving.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.upsertSecret(rawName.trim(), data, targetNs);
      setNotice(`Saved Kubernetes Secret '${rawName.trim()}' in '${targetNs}'.`);
      setRawName("");
      setRawRows([{ key: "", value: "" }]);
      setRawDrawerOpen(false);
      onRefresh();
    } catch (err) {
      setError(String(err));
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
      setNotice(`Saved Image Pull Secret '${pullName.trim()}' in '${targetNs}'.`);
      setPullUsername("");
      setPullPassword("");
      setPullDrawerOpen(false);
      onRefresh();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDeleteSecret() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteSecret(deleteTarget.name, deleteTarget.namespace);
      setNotice(`Deleted Secret '${deleteTarget.name}' from '${deleteTarget.namespace}'.`);
      setDeleteTarget(null);
      onRefresh();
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

  return (
    <div className="space-y-6">
      {isAllOrgs && (
        <ScopeGuardBanner
          message="Select an organization to configure AI providers, Kubernetes Secrets, or Registry Pull Secrets."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">
            AI Providers &amp; Secrets
          </h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Configure cloud or on-prem LLM, STT, TTS, and registry credentials in namespace-isolated
            Kubernetes Secrets.
          </p>
        </div>

        {canOperate && mode === "raw" && (
          <button
            onClick={() => {
              setError(null);
              setRawDrawerOpen(true);
            }}
            disabled={isAllOrgs}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Plus className="h-4 w-4" /> New Secret Set
          </button>
        )}
        {canOperate && mode === "pull" && (
          <button
            onClick={() => {
              setError(null);
              setPullDrawerOpen(true);
            }}
            disabled={isAllOrgs}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Plus className="h-4 w-4" /> Add Image Pull Secret
          </button>
        )}
      </div>

      {/* Segmented Top Tabs (matching Polar Ref 2) */}
      <div className="inline-flex rounded-xl border border-slate-200 bg-white p-1 text-xs shadow-2xs">
        <button
          onClick={() => setMode("providers")}
          className={`rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "providers"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          AI Provider Presets
        </button>
        <button
          onClick={() => setMode("raw")}
          className={`rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "raw"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          Raw Secret Sets ({rawSecrets.length})
        </button>
        <button
          onClick={() => setMode("pull")}
          className={`rounded-lg px-3.5 py-1.5 font-semibold transition ${
            mode === "pull"
              ? "bg-indigo-600 text-white shadow-2xs"
              : "text-slate-600 hover:bg-slate-50 hover:text-slate-900"
          }`}
        >
          Image Pull Secrets ({pullSecrets.length})
        </button>
      </div>

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {notice && (
        <div className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs font-medium text-emerald-800">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
          {notice}
        </div>
      )}

      {mode === "providers" && (
        <div className="space-y-4">
          {/* Search + Category filter bar */}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="relative w-full max-w-sm">
              <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
              <input
                value={providerQuery}
                onChange={(e) => setProviderQuery(e.target.value)}
                placeholder={`Search ${providers.length} Pipecat providers or env vars...`}
                className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400 focus:border-indigo-500 focus:outline-none"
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
                onClick={() => setCategory(c.id)}
                className={`rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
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
              No Pipecat providers match your search filter.
            </div>
          ) : (
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
              {filteredProviders.map((p) => (
                <div
                  key={p.id}
                  className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs transition hover:border-slate-300"
                >
                  <div>
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 items-center gap-2">
                        <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-slate-100 text-indigo-600">
                          <Sparkles className="h-4 w-4" />
                        </div>
                        <span className="truncate text-sm font-semibold text-slate-900">
                          {p.name}
                        </span>
                      </div>
                      {p.configured ? (
                        <span className="shrink-0 rounded-md bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700 ring-1 ring-inset ring-emerald-200">
                          Configured
                        </span>
                      ) : (
                        <span className="shrink-0 rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-500 uppercase">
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
                        <span className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2 py-0.5 text-[11px] text-slate-600">
                          <Globe className="h-3 w-3 text-slate-400" /> Custom URL
                        </span>
                      )}
                    </div>

                    <p className="mt-2.5 text-xs leading-relaxed text-slate-500">{p.description}</p>
                  </div>

                  {canOperate && (
                    <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
                      <a
                        href={p.docsUrl}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-[11px] font-medium text-slate-400 hover:text-indigo-600"
                      >
                        Docs <ExternalLink className="h-3 w-3" />
                      </a>
                      <button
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
              ))}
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
            rawSecrets.map((s) => (
              <div
                key={`${s.namespace}/${s.name}`}
                className="flex items-start justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs"
              >
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <KeyRound className="h-4 w-4 text-indigo-600" />
                    <span className="font-mono text-sm font-semibold text-slate-900">{s.name}</span>
                    {isAllOrgs && (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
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
                  <button
                    onClick={() => setDeleteTarget(s)}
                    className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                    title="Delete secret"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </div>
            ))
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
            pullSecrets.map((s) => (
              <div
                key={`${s.namespace}/${s.name}`}
                className="flex items-start justify-between rounded-xl border border-slate-200 bg-white p-4 shadow-2xs"
              >
                <div>
                  <div className="flex items-center gap-2">
                    <Container className="h-4 w-4 text-indigo-600" />
                    <span className="font-mono text-sm font-semibold text-slate-900">{s.name}</span>
                    {isAllOrgs && (
                      <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-600">
                        {s.namespace}
                      </span>
                    )}
                  </div>
                  <div className="mt-1 font-mono text-[11px] text-slate-500">{s.type}</div>
                </div>
                {canOperate && (
                  <button
                    onClick={() => setDeleteTarget(s)}
                    className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                    title="Delete pull secret"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                )}
              </div>
            ))
          )}
        </div>
      )}

      {/* Configure AI Provider Slide-Over Drawer (matching Polar Ref 2) */}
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
              {busy ? "Saving..." : "Save Secret"}
            </button>
          </>
        }
      >
        {activeProvider && (
          <form id="provider-config-form" onSubmit={handleSaveProvider} className="space-y-4">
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
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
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
                  className="w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              )}
            </div>

            {activeProvider.secretFields.map((f) => {
              const revealed = Boolean(showKeyMap[f.envVar]);
              return (
                <div key={f.envVar} className="space-y-1.5 text-xs">
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-slate-800">
                      {f.label}{" "}
                      <code className="rounded bg-slate-100 px-1 py-0.5 font-normal text-slate-600">
                        {f.envVar}
                      </code>
                    </span>
                    {f.configured && (
                      <span className="rounded-md bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700">
                        Configured
                      </span>
                    )}
                  </div>
                  <div className="relative">
                    <input
                      type={revealed ? "text" : "password"}
                      placeholder={
                        f.configured
                          ? "•••••••••••••••• (leave blank to keep existing)"
                          : f.placeholder
                      }
                      value={secretValues[f.envVar] || ""}
                      onChange={(e) =>
                        setSecretValues((prev) => ({ ...prev, [f.envVar]: e.target.value }))
                      }
                      className="w-full rounded-lg border border-slate-300 bg-white py-2 pr-9 pl-3 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                    <button
                      type="button"
                      onClick={() =>
                        setShowKeyMap((prev) => ({ ...prev, [f.envVar]: !revealed }))
                      }
                      className="absolute top-1/2 right-2.5 -translate-y-1/2 text-slate-400 hover:text-slate-700"
                      tabIndex={-1}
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
                      className="flex-1 rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                    />
                    {isModelField && activeProvider.supportsModelDiscovery && (
                      <button
                        type="button"
                        onClick={handleDiscoverModels}
                        disabled={discoverBusy}
                        className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-indigo-300 bg-indigo-50/50 px-3 py-2 text-xs font-semibold text-indigo-700 hover:bg-indigo-50 disabled:opacity-50"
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
                        className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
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
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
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

      {/* Raw Secret Set Slide-Over Drawer */}
      <SlideOverDrawer
        open={rawDrawerOpen}
        title="Create / Update Secret Set"
        subtitle={`Namespace: ${targetNs}`}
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
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Secret Set Name</span>
            <input
              value={rawName}
              onChange={(e) => setRawName(e.target.value)}
              placeholder="e.g. ai-provider-secrets"
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <KeyValueEditor
            label="Secret Key-Value Pairs"
            rows={rawRows}
            onChange={setRawRows}
            keyPlaceholder="OPENAI_API_KEY"
            valuePlaceholder="sk-..."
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
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Secret Name</span>
            <input
              value={pullName}
              onChange={(e) => setPullName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Registry Server</span>
            <input
              value={pullServer}
              onChange={(e) => setPullServer(e.target.value)}
              placeholder="ghcr.io"
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Username</span>
            <input
              value={pullUsername}
              onChange={(e) => setPullUsername(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Password / Access Token</span>
            <input
              type="password"
              value={pullPassword}
              onChange={(e) => setPullPassword(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        </form>
      </SlideOverDrawer>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete secret '${deleteTarget?.name}'?`}
        description={`This removes Kubernetes Secret '${deleteTarget?.name}' from namespace '${deleteTarget?.namespace}'. Agents referencing it may fail to start new pods.`}
        confirmLabel="Delete Secret"
        busy={busy}
        onConfirm={confirmDeleteSecret}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
