import React, { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Eye,
  Phone,
  Plus,
  Radio,
  Route,
  Trash2
} from "lucide-react";
import { api, formatApiError, type AgentResponse, type TelephonyProviderName } from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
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
  { id: "twilio", name: "Twilio", format: "TwiML XML", audio: "8kHz μ-law" },
  { id: "telnyx", name: "Telnyx", format: "TeXML", audio: "8kHz μ-law" },
  { id: "plivo", name: "Plivo", format: "Plivo XML", audio: "8kHz μ-law" },
  { id: "exotel", name: "Exotel", format: "JSON Stream", audio: "8kHz μ-law" },
  { id: "vonage", name: "Vonage", format: "NCCO JSON", audio: "16kHz L16 PCM" },
  { id: "jambonz", name: "Jambonz", format: "listen JSON", audio: "8kHz L16 PCM" },
  { id: "genesys", name: "Genesys", format: "AudioHook v2", audio: "8kHz μ-law bin" }
];

function httpToWs(base: string): string {
  const clean = base.replace(/\/+$/, "");
  if (clean.startsWith("https://")) return `wss://${clean.slice("https://".length)}`;
  if (clean.startsWith("http://")) return `ws://${clean.slice("http://".length)}`;
  return clean;
}

export function Sip({ agents, isSystemAdmin }: Props) {
  const toast = useToast();
  const [selectedAgentKey, setSelectedAgentKey] = useState(
    agents[0] ? `${agents[0].namespace}/${agents[0].name}` : ""
  );
  const [publicOrigin, setPublicOrigin] = useState(() => window.location.origin);
  const [preview, setPreview] = useState<{
    provider: string;
    contentType: string;
    body: string;
  } | null>(null);
  const [copiedPreview, setCopiedPreview] = useState(false);
  const [previewErr, setPreviewErr] = useState<string | null>(null);
  const [previewBusy, setPreviewBusy] = useState<string | null>(null);

  const [sipTrunks, setSipTrunks] = useState<Array<Record<string, unknown>>>([]);
  const [sipRules, setSipRules] = useState<Array<Record<string, unknown>>>([]);
  const [sipStatus, setSipStatus] = useState<string | null>(null);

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
    setCopiedPreview(false);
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
      setPreviewErr(formatApiError(err));
    } finally {
      setPreviewBusy(null);
    }
  }

  async function handleCreateTrunk(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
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
      toast.success("Created LiveKit SIP inbound trunk");
      await load();
    } catch (err) {
      toast.error("SIP trunk creation failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateRule(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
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
      toast.success("Created LiveKit SIP dispatch rule");
      await load();
    } catch (err) {
      toast.error("SIP dispatch rule failed", formatApiError(err));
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
      toast.success(
        `Deleted ${deleteTarget.kind === "trunk" ? "SIP trunk" : "dispatch rule"} '${deleteTarget.label}'`
      );
      setDeleteTarget(null);
      await load();
    } catch (err) {
      toast.error("Delete failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const baseHttp = publicOrigin.replace(/\/+$/, "");
  const baseWs = httpToWs(baseHttp);
  const isLocalOrigin = /^http:\/\/|^https?:\/\/(localhost|127\.0\.0\.1)/i.test(baseHttp);

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900">SIP &amp; Telephony</h1>
        <p className="mt-0.5 text-xs text-slate-500">
          Inbound PSTN carrier webhooks (7 Media Streams protocols) and cluster-global LiveKit SIP
          trunking.
        </p>
      </div>

      {/* Telephony Media Streams Webhooks & WS Endpoints */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="flex flex-col gap-3 border-b border-slate-200 px-5 py-4 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex items-start gap-2.5">
            <Radio className="mt-0.5 h-4 w-4 shrink-0 text-indigo-600" />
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
              className="rounded-lg border border-slate-300 bg-white py-1.5 pl-2.5 text-xs text-slate-900"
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
              placeholder="Public Gateway URL (https://voice.example.com)"
              aria-label="Public Gateway Base URL"
              className="w-60 rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 font-mono text-xs text-slate-900"
            />
          </div>
        </div>

        {isLocalOrigin && (
          <div className="flex items-center gap-2 border-b border-amber-200 bg-amber-50/70 px-5 py-2 text-[11px] text-amber-900">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0 text-amber-600" />
            <span>
              External PSTN carriers require a public <code className="font-mono">https://</code>{" "}
              domain or tunnel — replace <code className="font-mono">{baseHttp}</code> above before
              pasting into your carrier console.
            </span>
          </div>
        )}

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
                    <th className="whitespace-nowrap px-5 py-2.5">Carrier</th>
                    <th className="whitespace-nowrap px-4 py-2.5">Status</th>
                    <th className="whitespace-nowrap px-4 py-2.5">Inbound Webhook URL</th>
                    <th className="whitespace-nowrap px-4 py-2.5">Direct WebSocket URL</th>
                    <th className="whitespace-nowrap px-4 py-2.5 text-right">Response</th>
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
                        <td className="min-w-[165px] whitespace-nowrap px-5 py-3">
                          <div className="font-semibold text-slate-900">{carrier.name}</div>
                          <div className="text-[11px] text-slate-500">
                            {carrier.format} · {carrier.audio}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3">
                          <StatusBadge status={enabled ? "Enabled" : "Disabled"} />
                        </td>
                        <td className="px-4 py-3">
                          <CopyChip
                            value={webhookUrl}
                            display={webhookPath}
                            maxWidthClass="max-w-[235px]"
                          />
                        </td>
                        <td className="px-4 py-3">
                          <CopyChip value={wsUrl} display={wsPath} maxWidthClass="max-w-[235px]" />
                        </td>
                        <td className="whitespace-nowrap px-4 py-3 text-right">
                          <button
                            type="button"
                            disabled={!enabled || previewBusy === carrier.id}
                            onClick={() => void handlePreviewWebhook(carrier.id)}
                            className="inline-flex h-7 items-center gap-1 whitespace-nowrap rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-40"
                          >
                            <Eye className="h-3.5 w-3.5" />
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
                <div className="mb-2 flex items-center justify-between gap-2 text-xs">
                  <span className="font-semibold text-slate-800">
                    Live Webhook Payload · <span className="capitalize">{preview.provider}</span>{" "}
                    <span className="font-mono text-[11px] font-normal text-slate-500">
                      ({preview.contentType})
                    </span>
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        void navigator.clipboard.writeText(preview.body).then(() => {
                          setCopiedPreview(true);
                          setTimeout(() => setCopiedPreview(false), 1600);
                        });
                      }}
                      className="inline-flex h-7 items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      {copiedPreview ? (
                        <Check className="h-3.5 w-3.5 text-emerald-600" />
                      ) : (
                        <Copy className="h-3.5 w-3.5" />
                      )}
                      {copiedPreview ? "Copied" : "Copy"}
                    </button>
                    <button
                      type="button"
                      onClick={() => setPreview(null)}
                      className="inline-flex h-7 items-center rounded-md px-2 text-xs font-medium text-slate-500 hover:bg-slate-200/70 hover:text-slate-800"
                    >
                      Dismiss
                    </button>
                  </div>
                </div>
                <pre className="max-h-48 overflow-auto rounded-lg border border-slate-200 bg-slate-950 p-3.5 font-mono text-xs text-emerald-300">
                  {preview.body}
                </pre>
              </div>
            )}
          </>
        )}
      </div>

      {/* LiveKit SIP Trunking (System Admin cluster-global section with co-located actions) */}
      {isSystemAdmin && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <h2 className="text-base font-semibold text-slate-900">
                LiveKit SIP Trunking (Cluster-Global)
              </h2>
              <p className="text-xs text-slate-500">
                Terminate PSTN SIP trunks directly into LiveKit rooms with inbound dispatch rules.
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <button
                type="button"
                onClick={() => setTrunkDrawer(true)}
                disabled={Boolean(sipStatus)}
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 shadow-2xs hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Plus className="h-3.5 w-3.5" /> Add SIP Trunk
              </button>
              <button
                type="button"
                onClick={() => setRuleDrawer(true)}
                disabled={Boolean(sipStatus)}
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Plus className="h-3.5 w-3.5" /> Add Dispatch Rule
              </button>
            </div>
          </div>

          {sipStatus && (
            <div className="flex items-center gap-2.5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
              <AlertCircle className="h-4 w-4 shrink-0 text-amber-600" />
              {sipStatus}
            </div>
          )}

          <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
            {/* Inbound Trunks */}
            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <Phone className="h-4 w-4 text-indigo-600" />
                <h3 className="text-sm font-semibold text-slate-900">
                  LiveKit Inbound SIP Trunks ({sipTrunks.length})
                </h3>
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
                          type="button"
                          onClick={() => setDeleteTarget({ kind: "trunk", id, label })}
                          aria-label={`Delete SIP trunk ${label}`}
                          title="Delete SIP trunk"
                          className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600"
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
                <h3 className="text-sm font-semibold text-slate-900">
                  LiveKit SIP Dispatch Rules ({sipRules.length})
                </h3>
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
                          type="button"
                          onClick={() => setDeleteTarget({ kind: "rule", id, label })}
                          aria-label={`Delete dispatch rule ${label}`}
                          title="Delete dispatch rule"
                          className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600"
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
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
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
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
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
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
                />
              </label>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Room Prefix</span>
                <input
                  value={rulePrefix}
                  onChange={(e) => setRulePrefix(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
              </label>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Target Agent (optional)</span>
                <select
                  value={ruleAgent}
                  onChange={(e) => setRuleAgent(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900"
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
            onConfirm={() => void confirmDelete()}
            onCancel={() => setDeleteTarget(null)}
          />
        </div>
      )}
    </div>
  );
}
