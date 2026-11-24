import React, { useCallback, useEffect, useState } from "react";
import { AlertCircle, Check, Eye, Phone, Plus, Radio, Route, Trash2 } from "lucide-react";
import { api, type AgentResponse, type TelephonyProviderName } from "../api/client";
import { ConfirmDialog, CopyChip, SlideOverDrawer } from "../components/ui";

interface Props {
  agents: AgentResponse[];
  isSystemAdmin: boolean;
}

const TELEPHONY_CARRIERS: Array<{
  id: TelephonyProviderName;
  name: string;
  format: string;
  audio: string;
}> = [
  { id: "twilio", name: "Twilio", format: "TwiML XML", audio: "8kHz μ-law (base64)" },
  { id: "telnyx", name: "Telnyx", format: "TeXML", audio: "8kHz μ-law (base64)" },
  { id: "plivo", name: "Plivo", format: "Plivo XML", audio: "8kHz μ-law (base64)" },
  { id: "exotel", name: "Exotel", format: "JSON Stream", audio: "8kHz μ-law (base64)" },
  { id: "vonage", name: "Vonage", format: "NCCO JSON", audio: "16kHz L16 PCM" },
  { id: "jambonz", name: "Jambonz", format: "listen JSON", audio: "8kHz L16 PCM" },
  { id: "genesys", name: "Genesys", format: "AudioHook v2", audio: "8kHz μ-law binary" }
];

function httpToWs(base: string): string {
  const clean = base.replace(/\/+$/, "");
  if (clean.startsWith("https://")) return `wss://${clean.slice("https://".length)}`;
  if (clean.startsWith("http://")) return `ws://${clean.slice("http://".length)}`;
  return clean;
}

export function Sip({ agents, isSystemAdmin }: Props) {
  const [selectedAgentKey, setSelectedAgentKey] = useState(
    agents[0] ? `${agents[0].namespace}/${agents[0].name}` : ""
  );
  const [publicOrigin, setPublicOrigin] = useState(() => window.location.origin);
  const [preview, setPreview] = useState<{
    provider: string;
    contentType: string;
    body: string;
  } | null>(null);
  const [previewErr, setPreviewErr] = useState<string | null>(null);
  const [previewBusy, setPreviewBusy] = useState<string | null>(null);

  const [sipTrunks, setSipTrunks] = useState<Array<Record<string, unknown>>>([]);
  const [sipRules, setSipRules] = useState<Array<Record<string, unknown>>>([]);
  const [sipStatus, setSipStatus] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [trunkDrawer, setTrunkDrawer] = useState(false);
  const [trunkName, setTrunkName] = useState("");
  const [trunkNumbers, setTrunkNumbers] = useState("");

  const [ruleDrawer, setRuleDrawer] = useState(false);
  const [ruleName, setRuleName] = useState("");
  const [rulePrefix, setRulePrefix] = useState("sip-");
  const [ruleAgent, setRuleAgent] = useState("");
  const [ruleTrunkIds, setRuleTrunkIds] = useState<string[]>([]);

  const [deleteTarget, setDeleteTarget] = useState<{
    kind: "trunk" | "rule";
    id: string;
    label: string;
  } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!selectedAgentKey && agents.length > 0) {
      setSelectedAgentKey(`${agents[0].namespace}/${agents[0].name}`);
    }
  }, [agents, selectedAgentKey]);

  const selectedAgent =
    agents.find((a) => `${a.namespace}/${a.name}` === selectedAgentKey) || agents[0] || null;
  const enabledCarriers = new Set(
    selectedAgent?.spec.transports.websocket?.telephonyProviders ??
      TELEPHONY_CARRIERS.map((c) => c.id)
  );

  const load = useCallback(async () => {
    if (!isSystemAdmin) return;
    try {
      const [trunks, rules] = await Promise.all([
        api.listSipTrunks(),
        api.listSipDispatchRules()
      ]);
      setSipTrunks(trunks);
      setSipRules(rules);
      setSipStatus(null);
    } catch {
      setSipStatus("LiveKit SIP bridge is not enabled (set livekitSip.enabled=true in Helm).");
    }
  }, [isSystemAdmin]);

  useEffect(() => {
    void load();
  }, [load]);

  async function handlePreviewWebhook(provider: TelephonyProviderName) {
    if (!selectedAgent) return;
    setPreviewBusy(provider);
    setPreviewErr(null);
    try {
      const res = await api.previewTelephonyWebhook(
        selectedAgent.name,
        provider,
        selectedAgent.namespace
      );
      let formatted = res.body;
      if (res.contentType.includes("json")) {
        try {
          formatted = JSON.stringify(JSON.parse(res.body), null, 2);
        } catch {
          // keep raw
        }
      }
      setPreview({ provider, contentType: res.contentType, body: formatted });
    } catch (err) {
      setPreviewErr(String(err));
    } finally {
      setPreviewBusy(null);
    }
  }

  async function handleCreateTrunk(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setNotice(null);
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
      setTrunkDrawer(false);
      setNotice("Created LiveKit SIP inbound trunk.");
      await load();
    } catch (err) {
      setNotice(`SIP trunk error: ${err}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateRule(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setNotice(null);
    try {
      const selectedTrunks =
        ruleTrunkIds.length > 0
          ? ruleTrunkIds
          : sipTrunks.map((t) => String(t.sip_trunk_id || "")).filter(Boolean);
      await api.createSipDispatchRule({
        name: ruleName.trim(),
        roomPrefix: rulePrefix.trim() || "sip-",
        trunkIds: selectedTrunks,
        agentName: ruleAgent.trim() || null
      });
      setRuleName("");
      setRuleAgent("");
      setRuleTrunkIds([]);
      setRuleDrawer(false);
      setNotice("Created LiveKit SIP dispatch rule.");
      await load();
    } catch (err) {
      setNotice(`SIP dispatch rule error: ${err}`);
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      if (deleteTarget.kind === "trunk") {
        await api.deleteSipTrunk(deleteTarget.id);
      } else {
        await api.deleteSipDispatchRule(deleteTarget.id);
      }
      setDeleteTarget(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  const baseHttp = publicOrigin.replace(/\/+$/, "");
  const baseWs = httpToWs(baseHttp);

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">SIP &amp; Telephony</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Inbound PSTN carrier webhooks (7 Media Streams protocols) and cluster-global LiveKit SIP
            trunking.
          </p>
        </div>
        {isSystemAdmin && (
          <div className="flex items-center gap-2">
            <button
              onClick={() => setTrunkDrawer(true)}
              disabled={Boolean(sipStatus)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-2xs hover:bg-slate-50 disabled:opacity-40"
            >
              <Plus className="h-3.5 w-3.5" /> Add SIP Trunk
            </button>
            <button
              onClick={() => setRuleDrawer(true)}
              disabled={Boolean(sipStatus)}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-40"
            >
              <Plus className="h-3.5 w-3.5" /> Add Dispatch Rule
            </button>
          </div>
        )}
      </div>

      {/* Telephony Media Streams Webhooks & WS Endpoints */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-4">
          <div className="flex items-center gap-2">
            <Radio className="h-4 w-4 text-indigo-600" />
            <div>
              <h2 className="text-sm font-semibold text-slate-900">
                Telephony Media Streams &amp; Carrier Webhooks (7 Providers)
              </h2>
              <p className="text-[11px] text-slate-500">
                Pipecat Cloud-compatible org-scoped webhook URLs and{" "}
                <code className="font-mono">_pipecatCloudServiceHost</code> (
                <code className="font-mono">agent.org</code>) WebSocket routing.
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <select
              value={selectedAgent ? `${selectedAgent.namespace}/${selectedAgent.name}` : ""}
              onChange={(e) => {
                setSelectedAgentKey(e.target.value);
                setPreview(null);
              }}
              aria-label="Target Agent for Telephony Endpoints"
              className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            >
              {agents.length === 0 && <option value="">No agents deployed</option>}
              {agents.map((a) => (
                <option key={`${a.namespace}/${a.name}`} value={`${a.namespace}/${a.name}`}>
                  {a.name} · {a.namespace}
                </option>
              ))}
            </select>
            <input
              value={publicOrigin}
              onChange={(e) => setPublicOrigin(e.target.value)}
              placeholder="Public Gateway URL (e.g. https://voice.example.com)"
              aria-label="Public Gateway Base URL"
              className="w-60 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </div>
        </div>

        {!selectedAgent ? (
          <div className="px-6 py-10 text-center text-xs text-slate-500">
            Deploy an agent first to generate carrier webhook and Media Streams URLs.
          </div>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                  <tr>
                    <th className="px-5 py-2.5">Carrier</th>
                    <th className="px-4 py-2.5">Status</th>
                    <th className="px-4 py-2.5">Inbound Webhook URL (POST / GET)</th>
                    <th className="px-4 py-2.5">Direct WebSocket URL</th>
                    <th className="px-4 py-2.5 text-right">Response</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200/70">
                  {TELEPHONY_CARRIERS.map((carrier) => {
                    const enabled = enabledCarriers.has(carrier.id);
                    const org = selectedAgent.namespace;
                    const webhookPath = `/v1/public/webhooks/${org}/${selectedAgent.name}/${carrier.id}`;
                    const webhookUrl = `${baseHttp}${webhookPath}`;
                    const wsPath = `/ws/${carrier.id}?namespace=${encodeURIComponent(org)}&agent=${encodeURIComponent(selectedAgent.name)}`;
                    const wsUrl = `${baseWs}${wsPath}`;
                    return (
                      <tr key={carrier.id} className="hover:bg-slate-50/60">
                        <td className="px-5 py-3">
                          <div className="font-semibold text-slate-900">{carrier.name}</div>
                          <div className="text-[11px] text-slate-500">
                            {carrier.format} · {carrier.audio}
                          </div>
                        </td>
                        <td className="px-4 py-3">
                          {enabled ? (
                            <span className="inline-flex rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700 ring-1 ring-emerald-200">
                              Enabled
                            </span>
                          ) : (
                            <span className="inline-flex rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-500">
                              Disabled
                            </span>
                          )}
                        </td>
                        <td className="px-4 py-3">
                          <CopyChip value={webhookUrl} display={webhookPath} />
                        </td>
                        <td className="px-4 py-3">
                          <CopyChip value={wsUrl} display={wsPath} />
                        </td>
                        <td className="px-4 py-3 text-right">
                          <button
                            type="button"
                            disabled={!enabled || previewBusy === carrier.id}
                            onClick={() => void handlePreviewWebhook(carrier.id)}
                            className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-40"
                          >
                            <Eye className="h-3 w-3" />
                            {previewBusy === carrier.id ? "Loading..." : "Preview"}
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {previewErr && (
              <div className="border-t border-rose-200 bg-rose-50 px-5 py-3 text-xs text-rose-700">
                {previewErr}
              </div>
            )}

            {preview && (
              <div className="border-t border-slate-200 bg-slate-50/70 px-5 py-4">
                <div className="mb-2 flex items-center justify-between text-xs">
                  <span className="font-semibold text-slate-800">
                    Live Webhook Payload · <span className="capitalize">{preview.provider}</span>{" "}
                    <span className="font-mono text-[11px] font-normal text-slate-500">
                      ({preview.contentType})
                    </span>
                  </span>
                  <button
                    type="button"
                    onClick={() => setPreview(null)}
                    className="text-[11px] font-medium text-slate-500 hover:text-slate-800"
                  >
                    Dismiss
                  </button>
                </div>
                <pre className="max-h-48 overflow-auto rounded-lg border border-slate-200 bg-slate-900 p-3 font-mono text-[11px] text-emerald-300">
                  {preview.body}
                </pre>
              </div>
            )}
          </>
        )}
      </div>

      {/* LiveKit SIP Trunking (System Admin cluster-global section) */}
      {isSystemAdmin && (
        <>
          {sipStatus && (
            <div className="flex items-center gap-2.5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
              <AlertCircle className="h-4 w-4 shrink-0 text-amber-600" />
              {sipStatus}
            </div>
          )}

          {notice && (
            <div className="rounded-xl border border-indigo-200 bg-indigo-50 px-4 py-3 text-xs text-indigo-800">
              {notice}
            </div>
          )}

          <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
            {/* Inbound Trunks */}
            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <Phone className="h-4 w-4 text-indigo-600" />
                <h2 className="text-sm font-semibold text-slate-900">
                  LiveKit Inbound SIP Trunks ({sipTrunks.length})
                </h2>
              </div>
              {sipTrunks.length === 0 ? (
                <div className="px-6 py-10 text-center text-xs text-slate-500">
                  No SIP inbound trunks configured.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/80">
                  {sipTrunks.map((t, idx) => {
                    const id = String(t.sip_trunk_id || idx);
                    const label = String(t.name || id);
                    const nums = Array.isArray(t.numbers) ? (t.numbers as string[]) : [];
                    return (
                      <div
                        key={id}
                        className="flex items-center justify-between px-5 py-3.5 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="font-semibold text-slate-900">{label}</div>
                          <div className="mt-1 flex flex-wrap gap-1.5">
                            {nums.map((n) => (
                              <span
                                key={n}
                                className="rounded bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                              >
                                {n}
                              </span>
                            ))}
                          </div>
                        </div>
                        <button
                          onClick={() => setDeleteTarget({ kind: "trunk", id, label })}
                          className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Dispatch Rules */}
            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <Route className="h-4 w-4 text-emerald-600" />
                <h2 className="text-sm font-semibold text-slate-900">
                  LiveKit SIP Dispatch Rules ({sipRules.length})
                </h2>
              </div>
              {sipRules.length === 0 ? (
                <div className="px-6 py-10 text-center text-xs text-slate-500">
                  No SIP dispatch rules configured.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/80">
                  {sipRules.map((r, idx) => {
                    const id = String(r.sip_dispatch_rule_id || idx);
                    const label = String(r.name || id);
                    return (
                      <div
                        key={id}
                        className="flex items-center justify-between px-5 py-3.5 text-xs"
                      >
                        <div>
                          <div className="font-semibold text-slate-900">{label}</div>
                          <div className="mt-0.5 font-mono text-[11px] text-slate-500">{id}</div>
                        </div>
                        <button
                          onClick={() => setDeleteTarget({ kind: "rule", id, label })}
                          className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>

          {/* Add Trunk Drawer */}
          <SlideOverDrawer
            open={trunkDrawer}
            title="Add Inbound SIP Trunk"
            subtitle="Connect external PSTN phone numbers to LiveKit SIP."
            onClose={() => setTrunkDrawer(false)}
            footer={
              <>
                <button
                  type="button"
                  onClick={() => setTrunkDrawer(false)}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  form="sip-trunk-form"
                  disabled={busy}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {busy ? "Creating..." : "Create Trunk"}
                </button>
              </>
            }
          >
            <form id="sip-trunk-form" onSubmit={handleCreateTrunk} className="space-y-4">
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Trunk Name</span>
                <input
                  placeholder="e.g. twilio-us-east"
                  value={trunkName}
                  onChange={(e) => setTrunkName(e.target.value)}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </label>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">
                  Inbound Phone Numbers (comma-separated E.164)
                </span>
                <input
                  placeholder="+15551234567, +15559876543"
                  value={trunkNumbers}
                  onChange={(e) => setTrunkNumbers(e.target.value)}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </label>
            </form>
          </SlideOverDrawer>

          {/* Add Dispatch Rule Drawer */}
          <SlideOverDrawer
            open={ruleDrawer}
            title="Add SIP Dispatch Rule"
            subtitle="Route incoming SIP calls into individual LiveKit rooms."
            onClose={() => setRuleDrawer(false)}
            footer={
              <>
                <button
                  type="button"
                  onClick={() => setRuleDrawer(false)}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  form="sip-rule-form"
                  disabled={busy}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {busy ? "Creating..." : "Create Rule"}
                </button>
              </>
            }
          >
            <form id="sip-rule-form" onSubmit={handleCreateRule} className="space-y-4">
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Rule Name</span>
                <input
                  placeholder="e.g. inbound-support-route"
                  value={ruleName}
                  onChange={(e) => setRuleName(e.target.value)}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </label>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Room Prefix</span>
                <input
                  value={rulePrefix}
                  onChange={(e) => setRulePrefix(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                />
              </label>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Target Agent (optional)</span>
                <select
                  value={ruleAgent}
                  onChange={(e) => setRuleAgent(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
                >
                  <option value="">None (manual room dispatch)</option>
                  {agents.map((a) => (
                    <option key={`${a.namespace}/${a.name}`} value={a.name}>
                      {a.name} · {a.namespace}
                    </option>
                  ))}
                </select>
              </label>
              {sipTrunks.length > 0 && (
                <div className="space-y-1.5 text-xs">
                  <span className="block font-semibold text-slate-800">
                    Inbound SIP Trunks{" "}
                    <span className="font-normal text-slate-400">
                      (leave unselected to bind all trunks)
                    </span>
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    {sipTrunks.map((t, idx) => {
                      const id = String(t.sip_trunk_id || idx);
                      const label = String(t.name || id);
                      const selected = ruleTrunkIds.includes(id);
                      return (
                        <button
                          key={id}
                          type="button"
                          onClick={() =>
                            setRuleTrunkIds((prev) =>
                              prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
                            )
                          }
                          className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
                            selected
                              ? "border-indigo-600 bg-indigo-50 text-indigo-700"
                              : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                          }`}
                        >
                          {selected && <Check className="h-3 w-3" />}
                          {label}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </form>
          </SlideOverDrawer>

          <ConfirmDialog
            open={Boolean(deleteTarget)}
            title={`Delete ${deleteTarget?.kind === "trunk" ? "SIP trunk" : "dispatch rule"} '${deleteTarget?.label}'?`}
            description="Active or incoming SIP routing relying on this resource will stop immediately."
            confirmLabel="Delete"
            busy={busy}
            onConfirm={confirmDelete}
            onCancel={() => setDeleteTarget(null)}
          />
        </>
      )}
    </div>
  );
}
