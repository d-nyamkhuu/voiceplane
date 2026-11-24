import React, { useCallback, useEffect, useState } from "react";
import { CheckCircle2, Globe, KeyRound, Plus, RefreshCw, Sparkles, Trash2 } from "lucide-react";
import {
  api,
  getActiveNamespace,
  type AgentResponse,
  type ProviderDiscoverModelsResponse,
  type ProviderPreset,
  type SecretSetSummary
} from "../api/client";

interface Props {
  secrets: SecretSetSummary[];
  agents: AgentResponse[];
  organizations: Array<{ label: string; namespace: string }>;
  onRefresh: () => void;
}

export function Secrets({ secrets, agents, organizations, onRefresh }: Props) {
  const activeNamespace = getActiveNamespace();
  const defaultTargetNs =
    activeNamespace === "*" ? organizations[0]?.namespace || "pipecat-agents" : activeNamespace;
  const [targetNs, setTargetNs] = useState(defaultTargetNs);
  const [mode, setMode] = useState<"providers" | "raw">("providers");
  const [category, setCategory] = useState<string>("all");
  const [providers, setProviders] = useState<ProviderPreset[]>([]);
  const [activeProvider, setActiveProvider] = useState<ProviderPreset | null>(null);
  const [secretSetName, setSecretSetName] = useState("ai-provider-secrets");
  const [secretValues, setSecretValues] = useState<Record<string, string>>({});
  const [configValues, setConfigValues] = useState<Record<string, string>>({});
  const [attachAgent, setAttachAgent] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [discoverBusy, setDiscoverBusy] = useState(false);
  const [discovery, setDiscovery] = useState<ProviderDiscoverModelsResponse | null>(null);

  // Raw secret set state
  const [rawName, setRawName] = useState("");
  const [envLines, setEnvLines] = useState("OPENAI_API_KEY=\nDEEPGRAM_API_KEY=");
  const [busy, setBusy] = useState(false);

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
    setActiveProvider(p);
    setNotice(null);
    setDiscovery(null);
    const initSecrets: Record<string, string> = {};
    for (const f of p.secretFields) initSecrets[f.envVar] = "";
    const initConfigs: Record<string, string> = {};
    for (const f of p.configFields) initConfigs[f.envVar] = f.default;
    setSecretValues(initSecrets);
    setConfigValues(initConfigs);
    if (!attachAgent && agents.length > 0) setAttachAgent(agents[0].name);
  }

  async function handleDiscoverModels() {
    if (!activeProvider) return;
    setDiscoverBusy(true);
    setDiscovery(null);
    try {
      const primaryKeyEnv = activeProvider.secretFields[0]?.envVar;
      const apiKey = primaryKeyEnv ? secretValues[primaryKeyEnv] : undefined;
      const baseUrlEnv = activeProvider.baseUrlEnvVar || undefined;
      const baseUrl = baseUrlEnv ? configValues[baseUrlEnv] : undefined;
      const res = await api.discoverProviderModels(activeProvider.id, {
        apiKey: apiKey || undefined,
        baseUrl: baseUrl || undefined,
        secretSetName: secretSetName.trim() || undefined
      });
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
    if (!activeProvider) return;
    setBusy(true);
    setNotice(null);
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
        `Saved ${activeProvider.name} credentials to K8s Secret '${secretSetName}' in '${targetNs}'` +
          (res.attachedAgent ? ` and attached to '${res.attachedAgent}' (rev:${res.newRevision}).` : ".")
      );
      setActiveProvider(null);
      await loadProviders();
      onRefresh();
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateRaw(e: React.FormEvent) {
    e.preventDefault();
    const data: Record<string, string> = {};
    for (const line of envLines.split("\n")) {
      const idx = line.indexOf("=");
      if (idx > 0) {
        data[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
      }
    }
    setBusy(true);
    try {
      await api.upsertSecret(rawName.trim(), data, targetNs);
      setRawName("");
      onRefresh();
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(s: SecretSetSummary) {
    if (!confirm(`Delete Kubernetes Secret '${s.name}' in namespace '${s.namespace}'?`)) return;
    await api.deleteSecret(s.name, s.namespace);
    onRefresh();
  }

  const filteredProviders =
    category === "all" ? providers : providers.filter((p) => p.category === category);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-white">AI Providers &amp; Cluster Secrets</h1>
          <p className="text-xs text-slate-400">
            Configure Cloud or On-Prem LLM, STT, TTS, and transport tokens directly into
            namespace-isolated Kubernetes Secrets (
            <code className="text-indigo-300">{activeNamespace}</code>) with live model discovery.
          </p>
        </div>
        <div className="flex rounded-lg border border-slate-800 bg-slate-900 p-1 text-xs">
          <button
            onClick={() => setMode("providers")}
            className={`rounded-md px-3 py-1.5 font-medium ${
              mode === "providers" ? "bg-sky-600 text-white" : "text-slate-400 hover:text-slate-200"
            }`}
          >
            LLM / STT / TTS Presets
          </button>
          <button
            onClick={() => setMode("raw")}
            className={`rounded-md px-3 py-1.5 font-medium ${
              mode === "raw" ? "bg-sky-600 text-white" : "text-slate-400 hover:text-slate-200"
            }`}
          >
            Raw K8s Secret Sets ({secrets.length})
          </button>
        </div>
      </div>

      {notice && (
        <div className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-xs text-emerald-300">
          {notice}
        </div>
      )}

      {mode === "providers" ? (
        <div className="space-y-4">
          <div className="flex flex-wrap gap-2">
            {[
              { id: "all", label: "All Providers" },
              { id: "llm", label: "LLM" },
              { id: "stt", label: "STT (Speech-to-Text)" },
              { id: "tts", label: "TTS (Text-to-Speech)" },
              { id: "transport", label: "Transport & Audio" }
            ].map((c) => (
              <button
                key={c.id}
                onClick={() => setCategory(c.id)}
                className={`rounded-full border px-3 py-1 text-xs font-medium ${
                  category === c.id
                    ? "border-sky-500/50 bg-sky-500/15 text-sky-300"
                    : "border-slate-800 bg-slate-900 text-slate-400 hover:text-slate-200"
                }`}
              >
                {c.label}
              </button>
            ))}
          </div>

          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 lg:grid-cols-3">
            {filteredProviders.map((p) => (
              <div
                key={p.id}
                className="flex flex-col justify-between rounded-xl border border-slate-800 bg-slate-900/70 p-4"
              >
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <Sparkles className="h-4 w-4 text-sky-400" />
                      <span className="text-sm font-semibold text-white">{p.name}</span>
                    </div>
                    <span className="rounded bg-slate-800 px-2 py-0.5 text-[10px] font-semibold uppercase text-slate-300">
                      {p.category}
                    </span>
                  </div>
                  <p className="mt-2 text-xs text-slate-400">{p.description}</p>
                  <div className="mt-3 flex flex-wrap gap-1.5">
                    {p.secretFields.map((f) => (
                      <span
                        key={f.envVar}
                        className={`inline-flex items-center gap-1 rounded px-2 py-0.5 font-mono text-[10px] ${
                          f.configured
                            ? "bg-emerald-500/15 text-emerald-300"
                            : "bg-slate-800 text-slate-400"
                        }`}
                      >
                        {f.configured && <CheckCircle2 className="h-3 w-3" />}
                        {f.envVar}
                      </span>
                    ))}
                    {p.baseUrlEnvVar && (
                      <span className="inline-flex items-center gap-1 rounded bg-indigo-500/10 px-2 py-0.5 font-mono text-[10px] text-indigo-300">
                        <Globe className="h-2.5 w-2.5" /> custom URL
                      </span>
                    )}
                  </div>
                </div>
                <button
                  onClick={() => openProvider(p)}
                  className="mt-4 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs font-medium text-slate-200 hover:border-sky-500/50 hover:text-white"
                >
                  {p.configured ? "Update Endpoint / Token / Model" : "Configure Provider"}
                </button>
              </div>
            ))}
          </div>

          {activeProvider && (
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
              <form
                onSubmit={handleSaveProvider}
                className="max-h-[90vh] w-full max-w-lg space-y-4 overflow-y-auto rounded-2xl border border-slate-700 bg-slate-900 p-6"
              >
                <div className="flex items-center justify-between">
                  <div>
                    <h2 className="text-base font-semibold text-white">
                      Configure {activeProvider.name}
                    </h2>
                    <div className="font-mono text-[11px] text-indigo-300">
                      namespace: {activeNamespace}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={() => setActiveProvider(null)}
                    className="text-xs text-slate-400 hover:text-white"
                  >
                    Close
                  </button>
                </div>

                <label className="block text-xs">
                  <span className="text-slate-400">Target Kubernetes Secret Set</span>
                  <input
                    value={secretSetName}
                    onChange={(e) => setSecretSetName(e.target.value)}
                    required
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
                  />
                </label>

                {activeNamespace === "*" && (
                  <label className="block text-xs">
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

                {activeProvider.secretFields.map((f) => (
                  <label key={f.envVar} className="block text-xs">
                    <span className="text-slate-300">
                      {f.label} (<code className="text-amber-300">{f.envVar}</code>)
                    </span>
                    <input
                      type="password"
                      placeholder={
                        f.configured
                          ? "•••••••• (already set in namespace; leave blank to keep)"
                          : f.placeholder
                      }
                      value={secretValues[f.envVar] || ""}
                      onChange={(e) =>
                        setSecretValues((prev) => ({ ...prev, [f.envVar]: e.target.value }))
                      }
                      className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
                    />
                  </label>
                ))}

                {activeProvider.configFields.map((cf) => {
                  const listId = `models-${activeProvider.id}-${cf.envVar}`;
                  const isModelField = cf.kind === "model";
                  return (
                    <div key={cf.envVar} className="space-y-1 text-xs">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-slate-300">
                          {cf.label} (<code className="text-sky-300">{cf.envVar}</code>)
                        </span>
                        {isModelField && activeProvider.supportsModelDiscovery && (
                          <button
                            type="button"
                            onClick={handleDiscoverModels}
                            disabled={discoverBusy}
                            className="inline-flex items-center gap-1 rounded bg-sky-500/15 px-2 py-0.5 text-[11px] font-medium text-sky-300 hover:bg-sky-500/25 disabled:opacity-50"
                          >
                            <RefreshCw
                              className={`h-3 w-3 ${discoverBusy ? "animate-spin" : ""}`}
                            />
                            {discoverBusy ? "Checking..." : "Fetch Live Models"}
                          </button>
                        )}
                      </div>
                      <input
                        list={isModelField ? listId : undefined}
                        placeholder={cf.placeholder || cf.default}
                        value={configValues[cf.envVar] || ""}
                        onChange={(e) =>
                          setConfigValues((prev) => ({ ...prev, [cf.envVar]: e.target.value }))
                        }
                        className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
                      />
                      {isModelField && discovery?.models && discovery.models.length > 0 && (
                        <>
                          <datalist id={listId}>
                            {discovery.models.map((m) => (
                              <option key={m.id} value={m.id}>
                                {m.label || m.id}
                              </option>
                            ))}
                          </datalist>
                          <select
                            value={configValues[cf.envVar] || ""}
                            onChange={(e) =>
                              setConfigValues((prev) => ({
                                ...prev,
                                [cf.envVar]: e.target.value
                              }))
                            }
                            className="mt-1 w-full rounded-lg border border-emerald-500/30 bg-slate-950 px-2.5 py-1.5 font-mono text-[11px] text-emerald-200"
                          >
                            <option value="">
                              — Pick from {discovery.models.length} discovered models/voices —
                            </option>
                            {discovery.models.map((m) => (
                              <option key={m.id} value={m.id}>
                                {m.label && m.label !== m.id ? `${m.label} (${m.id})` : m.id}
                              </option>
                            ))}
                          </select>
                        </>
                      )}
                    </div>
                  );
                })}

                {discovery && (
                  <div
                    className={`rounded-lg border p-2.5 text-[11px] ${
                      discovery.ok
                        ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200"
                        : "border-rose-500/30 bg-rose-500/10 text-rose-200"
                    }`}
                  >
                    {discovery.ok ? (
                      <>
                        Connected to <code className="text-emerald-100">{discovery.endpoint}</code>{" "}
                        in {discovery.latencyMs}ms — found{" "}
                        <strong>{discovery.models.length}</strong> models/voices.
                      </>
                    ) : (
                      <>
                        Discovery failed ({discovery.endpoint}): {discovery.error}
                      </>
                    )}
                  </div>
                )}

                <label className="block text-xs">
                  <span className="text-slate-400">
                    Bind Secret &amp; Model Env to Agent (triggers zero-downtime rolling update)
                  </span>
                  <select
                    value={attachAgent}
                    onChange={(e) => setAttachAgent(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
                  >
                    <option value="">Save secret only (do not modify agents)</option>
                    {agents.map((a) => (
                      <option key={a.name} value={a.name}>
                        {a.name}
                      </option>
                    ))}
                  </select>
                </label>

                <div className="flex justify-end gap-2 pt-2">
                  <button
                    type="button"
                    onClick={() => setActiveProvider(null)}
                    className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300"
                  >
                    Cancel
                  </button>
                  <button
                    type="submit"
                    disabled={busy}
                    className="rounded-lg bg-sky-600 px-4 py-1.5 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
                  >
                    {busy ? "Saving..." : "Save to Kubernetes Secret"}
                  </button>
                </div>
              </form>
            </div>
          )}
        </div>
      ) : (
        <div className="space-y-6">
          <form
            onSubmit={handleCreateRaw}
            className="space-y-3 rounded-xl border border-slate-800 bg-slate-900/70 p-5"
          >
            <div className="text-sm font-semibold text-white">Create / Update Raw Secret Set</div>
            {activeNamespace === "*" && (
              <select
                value={targetNs}
                onChange={(e) => setTargetNs(e.target.value)}
                className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
              >
                {organizations.map((org) => (
                  <option key={org.namespace} value={org.namespace}>
                    Target org: {org.label}
                  </option>
                ))}
              </select>
            )}
            <input
              value={rawName}
              onChange={(e) => setRawName(e.target.value)}
              placeholder="Secret set name (e.g. ai-provider-secrets)"
              required
              className="w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
            />
            <textarea
              rows={4}
              value={envLines}
              onChange={(e) => setEnvLines(e.target.value)}
              className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-xs text-slate-200"
            />
            <button
              type="submit"
              disabled={busy}
              className="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-sky-500"
            >
              <Plus className="h-4 w-4" /> Save Secret Set
            </button>
          </form>

          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            {secrets.map((s) => (
              <div
                key={`${s.namespace}/${s.name}`}
                className="flex items-start justify-between rounded-xl border border-slate-800 bg-slate-900/70 p-4"
              >
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <KeyRound className="h-4 w-4 text-amber-400" />
                    <span className="font-mono text-sm font-semibold text-white">{s.name}</span>
                    {activeNamespace === "*" && (
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-[10px] text-amber-300">
                        ns:{s.namespace}
                      </span>
                    )}
                  </div>
                  <div className="mt-1 text-[11px] text-slate-500">{s.type}</div>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {s.keys.map((k) => (
                      <span
                        key={k}
                        className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-300"
                      >
                        {k}
                      </span>
                    ))}
                  </div>
                </div>
                <button
                  onClick={() => handleDelete(s)}
                  className="rounded p-1.5 text-rose-400 hover:bg-rose-500/10"
                >
                  <Trash2 className="h-4 w-4" />
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
