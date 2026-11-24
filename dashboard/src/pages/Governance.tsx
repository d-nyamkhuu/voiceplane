import React, { useCallback, useEffect, useState } from "react";
import { Bell, FolderKanban, History, Phone, Plus, Send, Trash2 } from "lucide-react";
import {
  api,
  getActiveNamespace,
  type ProjectRecord,
  type SessionAnalytics,
  type WebhookCreated,
  type WebhookDeliveryRecord,
  type WebhookRecord
} from "../api/client";

const ALL_EVENTS = [
  "session.started",
  "session.completed",
  "session.error",
  "pool.saturated_429",
  "agent.deployed"
];

export function Governance() {
  const activeNs = getActiveNamespace();
  const [webhooks, setWebhooks] = useState<WebhookRecord[]>([]);
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [analytics, setAnalytics] = useState<SessionAnalytics | null>(null);
  const [whName, setWhName] = useState("");
  const [whUrl, setWhUrl] = useState("");
  const [whNamespace, setWhNamespace] = useState(activeNs);
  const [whEvents, setWhEvents] = useState<string[]>([...ALL_EVENTS]);
  const [createdWh, setCreatedWh] = useState<WebhookCreated | null>(null);
  const [activeDeliveriesWh, setActiveDeliveriesWh] = useState<string | null>(null);
  const [deliveries, setDeliveries] = useState<WebhookDeliveryRecord[]>([]);

  const [projName, setProjName] = useState("");
  const [projNs, setProjNs] = useState("");
  const [notice, setNotice] = useState<string | null>(null);

  // LiveKit SIP Trunks & Dispatch Rules
  const [sipTrunks, setSipTrunks] = useState<Array<Record<string, unknown>>>([]);
  const [sipRules, setSipRules] = useState<Array<Record<string, unknown>>>([]);
  const [sipStatus, setSipStatus] = useState<string | null>(null);
  const [trunkName, setTrunkName] = useState("");
  const [trunkNumbers, setTrunkNumbers] = useState("");
  const [ruleName, setRuleName] = useState("");
  const [rulePrefix, setRulePrefix] = useState("sip-");
  const [ruleAgent, setRuleAgent] = useState("");

  const load = useCallback(async () => {
    const [wh, pr, an] = await Promise.all([
      api.listWebhooks().catch(() => []),
      api.listProjects().catch(() => []),
      api.getSessionAnalytics().catch(() => null)
    ]);
    setWebhooks(wh);
    setProjects(pr);
    setAnalytics(an);

    try {
      const [trunks, rules] = await Promise.all([
        api.listSipTrunks(),
        api.listSipDispatchRules()
      ]);
      setSipTrunks(trunks);
      setSipRules(rules);
      setSipStatus(null);
    } catch {
      setSipStatus("LiveKit SIP bridge not enabled (set livekitSip.enabled=true in Helm).");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  function toggleEvent(ev: string) {
    setWhEvents((prev) => (prev.includes(ev) ? prev.filter((x) => x !== ev) : [...prev, ev]));
  }

  async function handleCreateWebhook(e: React.FormEvent) {
    e.preventDefault();
    const res = await api.createWebhook({
      name: whName.trim(),
      url: whUrl.trim(),
      events: whEvents.length > 0 ? whEvents : ALL_EVENTS,
      namespace: whNamespace || "*"
    });
    setCreatedWh(res);
    setWhName("");
    setWhUrl("");
    await load();
  }

  async function handleTestWebhook(id: string) {
    const r = await api.testWebhook(id);
    setNotice(
      r.success
        ? `Webhook test delivered (HTTP ${r.statusCode})`
        : `Webhook delivery failed: ${r.error || r.statusCode}`
    );
    if (activeDeliveriesWh === id) {
      setDeliveries(await api.listWebhookDeliveries(id).catch(() => []));
    }
  }

  async function handleToggleDeliveries(id: string) {
    if (activeDeliveriesWh === id) {
      setActiveDeliveriesWh(null);
      return;
    }
    setActiveDeliveriesWh(id);
    setDeliveries(await api.listWebhookDeliveries(id).catch(() => []));
  }

  async function handleCreateProject(e: React.FormEvent) {
    e.preventDefault();
    await api.createProject({ name: projName.trim(), namespace: projNs.trim() });
    setProjName("");
    setProjNs("");
    setNotice("Created multi-tenant project, Kubernetes namespace, and ingress NetworkPolicy.");
    window.dispatchEvent(new Event("pipecat:projects-changed"));
    await load();
  }

  async function handleCreateSipTrunk(e: React.FormEvent) {
    e.preventDefault();
    try {
      await api.createSipTrunk({
        name: trunkName.trim(),
        numbers: trunkNumbers
          .split(",")
          .map((n) => n.trim())
          .filter(Boolean)
      });
      setTrunkName("");
      setTrunkNumbers("");
      setNotice("Created LiveKit SIP inbound trunk.");
      await load();
    } catch (err) {
      setNotice(`SIP trunk error: ${err}`);
    }
  }

  async function handleCreateSipRule(e: React.FormEvent) {
    e.preventDefault();
    try {
      await api.createSipDispatchRule({
        name: ruleName.trim(),
        roomPrefix: rulePrefix.trim() || "sip-",
        trunkIds: sipTrunks
          .map((t) => String(t.sip_trunk_id || ""))
          .filter(Boolean),
        agentName: ruleAgent.trim() || null
      });
      setRuleName("");
      setRuleAgent("");
      setNotice("Created LiveKit SIP dispatch rule.");
      await load();
    } catch (err) {
      setNotice(`SIP dispatch rule error: ${err}`);
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-lg font-semibold text-white">Governance, Webhooks, SIP &amp; Analytics</h1>
        <p className="text-xs text-slate-400">
          Multi-tenant Kubernetes projects, HMAC-signed event webhooks with delivery logs, LiveKit
          SIP trunking, and per-session telemetry rollups for{" "}
          <code className="text-indigo-300">{activeNs}</code>.
        </p>
      </div>

      {notice && (
        <div className="rounded-lg border border-sky-500/40 bg-sky-500/10 p-3 text-xs text-sky-200">
          {notice}
        </div>
      )}

      {analytics && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
            <div className="text-[11px] uppercase text-slate-400">Avg Duration</div>
            <div className="mt-1 text-xl font-semibold text-white">
              {(analytics.avgDurationMs / 1000).toFixed(1)}s
            </div>
          </div>
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
            <div className="text-[11px] uppercase text-slate-400">Avg TTFB / TTFA</div>
            <div className="mt-1 text-xl font-semibold text-emerald-300">
              {analytics.avgTtfbMs != null ? `${analytics.avgTtfbMs}ms` : "—"} /{" "}
              {analytics.avgTtfaMs != null ? `${analytics.avgTtfaMs}ms` : "—"}
            </div>
          </div>
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
            <div className="text-[11px] uppercase text-slate-400">LLM Tokens</div>
            <div className="mt-1 text-xl font-semibold text-sky-300">
              {analytics.totalLlmTokens.toLocaleString()}
            </div>
          </div>
          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
            <div className="text-[11px] uppercase text-slate-400">TTS Characters</div>
            <div className="mt-1 text-xl font-semibold text-indigo-300">
              {analytics.totalTtsChars.toLocaleString()}
            </div>
          </div>
        </div>
      )}

      {createdWh && (
        <div className="rounded-xl border border-emerald-500/40 bg-emerald-500/10 p-4 text-xs">
          <div className="font-semibold text-emerald-300">
            Webhook signing secret (shown once — verify X-Pipecat-Webhook-Signature):
          </div>
          <code className="mt-1 block rounded bg-slate-950 p-2 font-mono text-emerald-200">
            {createdWh.secret}
          </code>
        </div>
      )}

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
        <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center gap-2 text-sm font-semibold text-white">
            <Bell className="h-4 w-4 text-sky-400" /> Signed Event Webhooks
          </div>
          <form onSubmit={handleCreateWebhook} className="space-y-3">
            <div className="flex flex-wrap gap-2">
              <input
                placeholder="Label (e.g. pagerduty)"
                value={whName}
                onChange={(e) => setWhName(e.target.value)}
                required
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
              />
              <input
                type="url"
                placeholder="https://hooks.example.com/pipecat"
                value={whUrl}
                onChange={(e) => setWhUrl(e.target.value)}
                required
                className="flex-[2] rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
              />
              <select
                value={whNamespace}
                onChange={(e) => setWhNamespace(e.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-white"
              >
                <option value={activeNs}>ns: {activeNs}</option>
                <option value="*">ns: * (all)</option>
              </select>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap gap-1.5">
                {ALL_EVENTS.map((ev) => (
                  <button
                    type="button"
                    key={ev}
                    onClick={() => toggleEvent(ev)}
                    className={`rounded-full border px-2 py-0.5 font-mono text-[10px] ${
                      whEvents.includes(ev)
                        ? "border-sky-500/50 bg-sky-500/15 text-sky-300"
                        : "border-slate-700 bg-slate-950 text-slate-500"
                    }`}
                  >
                    {ev}
                  </button>
                ))}
              </div>
              <button
                type="submit"
                className="inline-flex items-center gap-1 rounded-lg bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-500"
              >
                <Plus className="h-3.5 w-3.5" /> Add
              </button>
            </div>
          </form>

          <div className="space-y-2">
            {webhooks.map((w) => (
              <div
                key={w.id}
                className="space-y-2 rounded-lg border border-slate-800 bg-slate-950 p-3 text-xs"
              >
                <div className="flex items-center justify-between">
                  <div className="min-w-0">
                    <div className="flex items-center gap-2 font-medium text-white">
                      <span>{w.name}</span>
                      <span className="rounded bg-indigo-500/15 px-1.5 py-0.5 font-mono text-[10px] text-indigo-300">
                        {w.namespace}
                      </span>
                    </div>
                    <div className="truncate font-mono text-[11px] text-slate-400">{w.url}</div>
                    <div className="mt-1 font-mono text-[10px] text-slate-500">
                      {w.events.join(", ")}
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <button
                      onClick={() => handleToggleDeliveries(w.id)}
                      className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-1 text-slate-300 hover:bg-slate-700"
                      title="View recent deliveries"
                    >
                      <History className="h-3 w-3" /> Logs
                    </button>
                    <button
                      onClick={() => handleTestWebhook(w.id)}
                      className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-1 text-sky-300 hover:bg-slate-700"
                    >
                      <Send className="h-3 w-3" /> Test
                    </button>
                    <button
                      onClick={async () => {
                        await api.deleteWebhook(w.id);
                        await load();
                      }}
                      className="rounded p-1 text-rose-400 hover:bg-rose-500/10"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </button>
                  </div>
                </div>

                {activeDeliveriesWh === w.id && (
                  <div className="border-t border-slate-800 pt-2">
                    {deliveries.length === 0 ? (
                      <div className="text-[11px] text-slate-500">No deliveries recorded yet.</div>
                    ) : (
                      <div className="max-h-40 space-y-1 overflow-y-auto font-mono text-[10px]">
                        {deliveries.map((d) => (
                          <div
                            key={d.id}
                            className="flex items-center justify-between rounded bg-slate-900 px-2 py-1"
                          >
                            <span className={d.success ? "text-emerald-300" : "text-rose-300"}>
                              {d.success ? "OK" : "FAIL"} ({d.statusCode || "err"}) {d.eventType}
                            </span>
                            <span className="text-slate-500">
                              {new Date(d.createdAt).toLocaleTimeString()}
                            </span>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>

        <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
          <div className="flex items-center gap-2 text-sm font-semibold text-white">
            <FolderKanban className="h-4 w-4 text-indigo-400" /> Organizations (Pipecat Cloud Orgs /
            K8s Namespaces)
          </div>
          <p className="text-[11px] text-slate-400">
            Each Organization maps 1:1 to an isolated Kubernetes Namespace + NetworkPolicy and is
            exposed natively via <code>/v1/organizations/&#123;org&#125;/*</code> for the{" "}
            <code>pipecatcloud</code> SDK.
          </p>
          <form onSubmit={handleCreateProject} className="flex flex-wrap gap-2">
            <input
              placeholder="org-slug (e.g. team-sales)"
              value={projName}
              onChange={(e) => setProjName(e.target.value)}
              required
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
            />
            <input
              placeholder="k8s-namespace"
              value={projNs}
              onChange={(e) => setProjNs(e.target.value)}
              required
              className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
            />
            <button
              type="submit"
              className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-500"
            >
              <Plus className="h-3.5 w-3.5" /> Create
            </button>
          </form>

          <div className="space-y-2">
            {projects.map((p) => (
              <div
                key={p.id}
                className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950 p-3 text-xs"
              >
                <div>
                  <div className="font-medium text-white">{p.name}</div>
                  <div className="font-mono text-[11px] text-indigo-300">ns: {p.namespace}</div>
                </div>
                <button
                  onClick={async () => {
                    await api.deleteProject(p.id);
                    window.dispatchEvent(new Event("pipecat:projects-changed"));
                    await load();
                  }}
                  className="rounded p-1 text-rose-400 hover:bg-rose-500/10"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* LiveKit SIP Trunking & Dispatch Rules */}
      <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2 text-sm font-semibold text-white">
            <Phone className="h-4 w-4 text-emerald-400" /> LiveKit SIP Trunks &amp; Dispatch Rules
          </div>
          {sipStatus && <span className="text-[11px] text-amber-300">{sipStatus}</span>}
        </div>
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div className="space-y-3">
            <div className="text-xs font-medium text-slate-300">Inbound SIP Trunks</div>
            <form onSubmit={handleCreateSipTrunk} className="flex flex-wrap gap-2">
              <input
                placeholder="Trunk name"
                value={trunkName}
                onChange={(e) => setTrunkName(e.target.value)}
                required
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
              />
              <input
                placeholder="+15551234567, +1555..."
                value={trunkNumbers}
                onChange={(e) => setTrunkNumbers(e.target.value)}
                required
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 font-mono text-xs text-white"
              />
              <button
                type="submit"
                className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
              >
                Add Trunk
              </button>
            </form>
            {sipTrunks.map((t, idx) => (
              <div
                key={String(t.sip_trunk_id || idx)}
                className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950 p-2.5 text-xs"
              >
                <div className="font-mono text-[11px] text-slate-300">
                  {String(t.name || t.sip_trunk_id)} — {JSON.stringify(t.numbers || [])}
                </div>
                <button
                  onClick={async () => {
                    await api.deleteSipTrunk(String(t.sip_trunk_id));
                    await load();
                  }}
                  className="text-rose-400 hover:text-rose-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>

          <div className="space-y-3">
            <div className="text-xs font-medium text-slate-300">SIP Dispatch Rules</div>
            <form onSubmit={handleCreateSipRule} className="flex flex-wrap gap-2">
              <input
                placeholder="Rule name"
                value={ruleName}
                onChange={(e) => setRuleName(e.target.value)}
                required
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
              />
              <input
                placeholder="Room prefix (sip-)"
                value={rulePrefix}
                onChange={(e) => setRulePrefix(e.target.value)}
                className="w-28 rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 font-mono text-xs text-white"
              />
              <input
                placeholder="Agent name (optional)"
                value={ruleAgent}
                onChange={(e) => setRuleAgent(e.target.value)}
                className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-white"
              />
              <button
                type="submit"
                className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
              >
                Add Rule
              </button>
            </form>
            {sipRules.map((r, idx) => (
              <div
                key={String(r.sip_dispatch_rule_id || idx)}
                className="flex items-center justify-between rounded-lg border border-slate-800 bg-slate-950 p-2.5 text-xs"
              >
                <div className="font-mono text-[11px] text-slate-300">
                  {String(r.name || r.sip_dispatch_rule_id)}
                </div>
                <button
                  onClick={async () => {
                    await api.deleteSipDispatchRule(String(r.sip_dispatch_rule_id));
                    await load();
                  }}
                  className="text-rose-400 hover:text-rose-300"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
