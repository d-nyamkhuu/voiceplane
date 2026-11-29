import React, { useCallback, useEffect, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Eye,
  Phone,
  PhoneOutgoing,
  Plus,
  Radio,
  Route,
  ShieldCheck,
  Trash2
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type AgentResponse,
  type OutboundDialResponse,
  type SecretSetSummary,
  type SipDispatchRuleRecord,
  type SipInboundTrunkRecord,
  type SipOutboundTrunkRecord,
  type TelephonyProviderName
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  ConfirmDialog,
  CopyChip,
  ScopeGuardBanner,
  SlideOverDrawer,
  type OrgOption
} from "../components/ui";
import { useCopyFeedback } from "../hooks/useCopyFeedback";

interface Props {
  agents: AgentResponse[];
  secrets?: SecretSetSummary[];
  isSystemAdmin: boolean;
  canAdmin?: boolean;
  canOperate?: boolean;
  organizations?: OrgOption[];
  gatewayPublicUrl?: string | null;
  onSwitchOrg?: (ns: string) => void;
  onRefresh?: () => void;
}

interface SipResources {
  trunks: SipInboundTrunkRecord[];
  outTrunks: SipOutboundTrunkRecord[];
  rules: SipDispatchRuleRecord[];
}

async function fetchSipResources(
  queryNs: string | undefined,
  canAdmin: boolean,
  signal?: AbortSignal
): Promise<SipResources> {
  if (canAdmin) {
    const [trunks, outTrunks, rules] = await Promise.all([
      api.listSipTrunks(queryNs, signal),
      api.listSipOutboundTrunks(queryNs, signal),
      api.listSipDispatchRules(queryNs, signal)
    ]);
    return { trunks, outTrunks, rules };
  }
  const rules = await api.listSipDispatchRules(queryNs, signal);
  return { trunks: [], outTrunks: [], rules };
}

function formatSipLoadError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err);
  if (raw.startsWith("404:") || raw.startsWith("501:") || /not enabled/i.test(raw)) {
    return "LiveKit SIP bridge is not enabled (set sip.enabled=true in Helm).";
  }
  return `Failed to load LiveKit SIP resources: ${formatApiError(err)}`;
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

export function Sip({
  agents,
  secrets = [],
  isSystemAdmin,
  canAdmin = isSystemAdmin,
  canOperate = true,
  organizations = [],
  gatewayPublicUrl,
  onSwitchOrg,
  onRefresh
}: Props) {
  const toast = useToast();
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";

  const [selectedAgentKey, setSelectedAgentKey] = useState(
    agents[0] ? `${agents[0].namespace}/${agents[0].name}` : ""
  );
  const [publicOrigin, setPublicOrigin] = useState(
    () => (gatewayPublicUrl || "").replace(/\/+$/, "") || window.location.origin
  );
  const [preview, setPreview] = useState<{
    provider: string;
    contentType: string;
    body: string;
  } | null>(null);
  const { copied: copiedPreview, copy: copyPreview, reset: resetCopiedPreview } = useCopyFeedback();
  const [previewErr, setPreviewErr] = useState<string | null>(null);
  const [previewBusy, setPreviewBusy] = useState<string | null>(null);

  const [sipTrunks, setSipTrunks] = useState<SipInboundTrunkRecord[]>([]);
  const [outboundTrunks, setOutboundTrunks] = useState<SipOutboundTrunkRecord[]>([]);
  const [sipRules, setSipRules] = useState<SipDispatchRuleRecord[]>([]);
  const [sipStatus, setSipStatus] = useState<string | null>(null);

  // Inbound Trunk drawer
  const [trunkDrawer, setTrunkDrawer] = useState(false);
  const [trunkName, setTrunkName] = useState("");
  const [trunkNumbers, setTrunkNumbers] = useState("");
  const [trunkAllowedAddresses, setTrunkAllowedAddresses] = useState("");
  const [trunkAuthUser, setTrunkAuthUser] = useState("");
  const [trunkAuthPass, setTrunkAuthPass] = useState("");

  // Outbound Trunk drawer
  const [outTrunkDrawer, setOutTrunkDrawer] = useState(false);
  const [outTrunkName, setOutTrunkName] = useState("");
  const [outTrunkAddress, setOutTrunkAddress] = useState("");
  const [outTrunkNumbers, setOutTrunkNumbers] = useState("");
  const [outTrunkTransport, setOutTrunkTransport] = useState<"udp" | "tcp" | "tls">("udp");
  const [outTrunkAuthUser, setOutTrunkAuthUser] = useState("");
  const [outTrunkAuthPass, setOutTrunkAuthPass] = useState("");

  // Dispatch Rule drawer
  const [ruleDrawer, setRuleDrawer] = useState(false);
  const [ruleName, setRuleName] = useState("");
  const [rulePrefix, setRulePrefix] = useState("sip-");
  const [ruleAgent, setRuleAgent] = useState("");
  const [ruleTrunkIds, setRuleTrunkIds] = useState<string[]>([]);
  const [ruleManualTrunkIds, setRuleManualTrunkIds] = useState("");

  // Outbound Dial (Dialout) drawer
  const [dialDrawer, setDialDrawer] = useState(false);
  const [dialAgentKey, setDialAgentKey] = useState("");
  const [dialProvider, setDialProvider] = useState<"livekit_sip" | "twilio" | "telnyx" | "sip">(
    "livekit_sip"
  );
  const [dialToNumber, setDialToNumber] = useState("");
  const [dialFromNumber, setDialFromNumber] = useState("");
  const [dialSipTrunkId, setDialSipTrunkId] = useState("");
  const [dialSecretRef, setDialSecretRef] = useState("");
  const [dialRecordSession, setDialRecordSession] = useState(false);
  const [dialBodyJson, setDialBodyJson] = useState("{\n  \"campaign\": \"outbound-test\"\n}");
  const [dialError, setDialError] = useState<string | null>(null);
  const [lastDialout, setLastDialout] = useState<OutboundDialResponse | null>(null);

  const [deleteTarget, setDeleteTarget] = useState<{
    kind: "trunk" | "outbound_trunk" | "rule";
    id: string;
    label: string;
  } | null>(null);
  const [busy, setBusy] = useState(false);

  const selectedAgent =
    agents.find((a) => `${a.namespace}/${a.name}` === selectedAgentKey) || agents[0] || null;
  const dialTargetAgent =
    agents.find((a) => `${a.namespace}/${a.name}` === dialAgentKey) || agents[0] || null;
  const enabledCarriers = new Set(
    selectedAgent?.spec.transports.websocket?.telephonyProviders ??
      TELEPHONY_CARRIERS.map((c) => c.id)
  );

  const queryNs = isAllOrgs ? undefined : activeNs;

  const load = useCallback(
    async (signal?: AbortSignal) => {
      if (!canOperate || (isAllOrgs && !isSystemAdmin)) return;
      try {
        const res = await fetchSipResources(queryNs, canAdmin, signal);
        if (signal?.aborted) return;
        setSipTrunks(res.trunks);
        setOutboundTrunks(res.outTrunks);
        setSipRules(res.rules);
        setSipStatus(null);
      } catch (err) {
        if (signal?.aborted || (err instanceof DOMException && err.name === "AbortError")) return;
        setSipStatus(formatSipLoadError(err));
      }
    },
    [canAdmin, canOperate, isAllOrgs, isSystemAdmin, queryNs]
  );

  useEffect(() => {
    if (!canOperate || (isAllOrgs && !isSystemAdmin)) return;
    const controller = new AbortController();
    void fetchSipResources(queryNs, canAdmin, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setSipTrunks(res.trunks);
        setOutboundTrunks(res.outTrunks);
        setSipRules(res.rules);
        setSipStatus(null);
      })
      .catch((err) => {
        if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) {
          return;
        }
        setSipStatus(formatSipLoadError(err));
      });
    return () => controller.abort();
  }, [canAdmin, canOperate, isAllOrgs, isSystemAdmin, queryNs]);

  async function handlePreviewWebhook(provider: TelephonyProviderName) {
    if (!selectedAgent) return;
    setPreviewBusy(provider);
    setPreviewErr(null);
    resetCopiedPreview();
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
      const allowed = trunkAllowedAddresses
        .split(",")
        .map((c) => c.trim())
        .filter(Boolean);
      await api.createSipTrunk({
        name: trunkName.trim(),
        numbers: trunkNumbers
          .split(",")
          .map((n) => n.trim())
          .filter(Boolean),
        ...(allowed.length > 0 ? { allowedAddresses: allowed } : {}),
        ...(trunkAuthUser.trim() ? { authUsername: trunkAuthUser.trim() } : {}),
        ...(trunkAuthPass ? { authPassword: trunkAuthPass } : {}),
        ...(queryNs ? { namespace: queryNs } : {})
      });
      setTrunkName("");
      setTrunkNumbers("");
      setTrunkAllowedAddresses("");
      setTrunkAuthUser("");
      setTrunkAuthPass("");
      setTrunkDrawer(false);
      toast.success("Created LiveKit SIP inbound trunk");
      await load();
    } catch (err) {
      toast.error("SIP trunk creation failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateOutboundTrunk(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const numbers = outTrunkNumbers
        .split(",")
        .map((n) => n.trim())
        .filter(Boolean);
      await api.createSipOutboundTrunk({
        name: outTrunkName.trim(),
        address: outTrunkAddress.trim(),
        numbers,
        transport: outTrunkTransport,
        ...(outTrunkAuthUser.trim() ? { authUsername: outTrunkAuthUser.trim() } : {}),
        ...(outTrunkAuthPass ? { authPassword: outTrunkAuthPass } : {}),
        ...(queryNs ? { namespace: queryNs } : {})
      });
      setOutTrunkName("");
      setOutTrunkAddress("");
      setOutTrunkNumbers("");
      setOutTrunkAuthUser("");
      setOutTrunkAuthPass("");
      setOutTrunkDrawer(false);
      toast.success("Created LiveKit SIP outbound trunk");
      await load();
    } catch (err) {
      toast.error("Outbound SIP trunk creation failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateRule(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const manualTrunks = ruleManualTrunkIds
        .split(",")
        .map((id) => id.trim())
        .filter(Boolean);
      const selectedTrunks =
        canAdmin && sipTrunks.length > 0
          ? ruleTrunkIds.length > 0
            ? ruleTrunkIds
            : sipTrunks.map((t) => String(t.sip_trunk_id || t.sipTrunkId || "")).filter(Boolean)
          : manualTrunks;
      await api.createSipDispatchRule({
        name: ruleName.trim(),
        roomPrefix: rulePrefix.trim() || "sip-",
        trunkIds: selectedTrunks,
        agentName: ruleAgent.trim() || null,
        ...(queryNs ? { namespace: queryNs } : {})
      });
      setRuleName("");
      setRuleAgent("");
      setRuleTrunkIds([]);
      setRuleManualTrunkIds("");
      setRuleDrawer(false);
      toast.success("Created LiveKit SIP dispatch rule");
      await load();
    } catch (err) {
      toast.error("SIP dispatch rule failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleDialout(e: React.FormEvent) {
    e.preventDefault();
    if (!dialTargetAgent) {
      setDialError("Select a target agent first.");
      return;
    }
    let parsedBody: Record<string, unknown> = {};
    if (dialBodyJson.trim()) {
      try {
        const raw = JSON.parse(dialBodyJson);
        if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
          throw new Error("Context body must be a JSON object.");
        }
        parsedBody = raw as Record<string, unknown>;
      } catch (err) {
        setDialError(err instanceof Error ? err.message : "Invalid JSON context body.");
        return;
      }
    }
    setBusy(true);
    setDialError(null);
    try {
      const res = await api.dialoutAgent(
        dialTargetAgent.name,
        {
          toNumber: dialToNumber.trim(),
          ...(dialFromNumber.trim() ? { fromNumber: dialFromNumber.trim() } : {}),
          provider: dialProvider,
          ...(dialSipTrunkId.trim() ? { sipTrunkId: dialSipTrunkId.trim() } : {}),
          ...(dialSecretRef.trim() ? { secretRef: dialSecretRef.trim() } : {}),
          recordSession: dialRecordSession,
          body: parsedBody
        },
        dialTargetAgent.namespace
      );
      setLastDialout(res);
      setDialDrawer(false);
      toast.success(
        `Dialing ${res.toNumber}`,
        `Agent '${res.agentName}' via ${res.provider}${res.sessionId ? ` (session ${res.sessionId.slice(0, 12)})` : ""}`
      );
      onRefresh?.();
    } catch (err) {
      setDialError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      if (deleteTarget.kind === "trunk") {
        await api.deleteSipTrunk(deleteTarget.id, queryNs);
      } else if (deleteTarget.kind === "outbound_trunk") {
        await api.deleteSipOutboundTrunk(deleteTarget.id, queryNs);
      } else {
        await api.deleteSipDispatchRule(deleteTarget.id, queryNs);
      }
      const kindLabel =
        deleteTarget.kind === "trunk"
          ? "inbound SIP trunk"
          : deleteTarget.kind === "outbound_trunk"
            ? "outbound SIP trunk"
            : "dispatch rule";
      toast.success(`Deleted ${kindLabel} '${deleteTarget.label}'`);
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
  const orgSecrets = secrets.filter(
    (s) =>
      s.type !== "kubernetes.io/dockerconfigjson" &&
      (!dialTargetAgent || s.namespace === dialTargetAgent.namespace)
  );
  const mutationsDisabled = isAllOrgs && !isSystemAdmin;

  return (
    <div className="space-y-6">
      {isAllOrgs && onSwitchOrg && (
        <ScopeGuardBanner
          message="Select a specific organization to place outbound calls or create organization-scoped SIP trunks."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">SIP &amp; Telephony</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Inbound PSTN carrier webhooks (7 Media Streams protocols), LiveKit SIP inbound/outbound
            trunking, and outbound agent dialout.
          </p>
        </div>
        {canOperate && (
          <button
            type="button"
            disabled={agents.length === 0 || isAllOrgs}
            title={
              isAllOrgs
                ? "Select an organization to place an outbound call"
                : agents.length === 0
                  ? "Deploy an agent first"
                  : undefined
            }
            onClick={() => {
              setDialError(null);
              setDialDrawer(true);
            }}
            className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <PhoneOutgoing className="h-4 w-4" /> Place Outbound Call
          </button>
        )}
      </div>

      {/* Outbound Call Result Strip */}
      {lastDialout && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50/70 px-4 py-3 text-xs text-emerald-950">
          <div className="flex flex-wrap items-center gap-2">
            <PhoneOutgoing className="h-4 w-4 text-emerald-600" />
            <span>
              Outbound call to <strong className="font-mono">{lastDialout.toNumber}</strong> on{" "}
              <strong>{lastDialout.agentName}</strong> ({lastDialout.provider}) — status:{" "}
              <code className="rounded bg-white px-1.5 py-0.5 font-mono">{lastDialout.status}</code>
            </span>
            {lastDialout.sessionId && (
              <CopyChip
                value={lastDialout.sessionId}
                display={`Session: ${lastDialout.sessionId.slice(0, 12)}`}
              />
            )}
            {lastDialout.callId && (
              <CopyChip value={lastDialout.callId} display={`Call: ${lastDialout.callId}`} />
            )}
          </div>
          <button
            type="button"
            onClick={() => setLastDialout(null)}
            className="text-[11px] font-medium text-emerald-800 hover:underline"
          >
            Dismiss
          </button>
        </div>
      )}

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

        {/* Carrier Webhook Authentication Notice */}
        <div className="flex items-start gap-2.5 border-b border-indigo-100 bg-indigo-50/50 px-5 py-2.5 text-[11px] text-slate-700">
          <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-indigo-600" />
          <div>
            <strong className="font-semibold text-slate-900">Carrier Webhook Authentication:</strong>{" "}
            Point your carrier at the <strong className="font-semibold">Inbound Webhook URL</strong>{" "}
            with{" "}
            <code className="rounded bg-white px-1 py-0.5 font-mono text-indigo-700">
              ?token=&lt;VOICEPLANE_TELEPHONY_AUTH_SECRET&gt;
            </code>{" "}
            (included in the copied URLs below); the gateway answers with a stream URL carrying a
            single-use token. A <strong className="font-semibold">Direct WebSocket URL</strong> never
            accepts the secret in its query string: send it, or a public key, as{" "}
            <code className="rounded bg-white px-1 py-0.5 font-mono">Authorization: Bearer …</code>{" "}
            (carriers that cannot set headers must use the webhook URL).
            Twilio webhooks also verify native{" "}
            <code className="rounded bg-white px-1 py-0.5 font-mono">X-Twilio-Signature</code>{" "}
            automatically when <code className="font-mono">VOICEPLANE_TWILIO_AUTH_TOKEN</code> is
            configured on the Gateway.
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
                    <th className="whitespace-nowrap px-4 py-2.5">
                      Inbound Webhook URL (?token=...)
                    </th>
                    <th className="whitespace-nowrap px-4 py-2.5">
                      Direct WebSocket URL (Authorization header)
                    </th>
                    <th className="whitespace-nowrap px-4 py-2.5 text-right">Response</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200/70">
                  {TELEPHONY_CARRIERS.map((carrier) => {
                    const enabled = enabledCarriers.has(carrier.id);
                    const org = selectedAgent.namespace;
                    const webhookPath = `/v1/public/webhooks/${org}/${selectedAgent.name}/${carrier.id}?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>`;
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
                            maxWidthClass="max-w-[265px]"
                          />
                        </td>
                        <td className="px-4 py-3">
                          <CopyChip
                            value={wsUrl}
                            display={wsPath}
                            maxWidthClass="max-w-[245px]"
                          />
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
                      onClick={() => void copyPreview(preview.body)}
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
                <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-slate-200 bg-slate-950 p-3.5 font-mono text-xs text-emerald-300">
                  {preview.body}
                </pre>
              </div>
            )}
          </>
        )}
      </div>

      {/* LiveKit SIP Trunking (Accessible to Operator, Admin, and System Admin) */}
      {canOperate && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div>
              <h2 className="text-base font-semibold text-slate-900">
                LiveKit SIP Trunking ({isAllOrgs ? "Cluster-Wide" : activeNs})
              </h2>
              <p className="text-xs text-slate-500">
                {canAdmin
                  ? "Configure inbound/outbound SIP trunks and automatic LiveKit room dispatch rules."
                  : "Manage automatic LiveKit room dispatch rules. SIP trunk management requires Org Admin or System Admin role."}
              </p>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-2">
              {canAdmin && (
                <>
                  <button
                    type="button"
                    onClick={() => setTrunkDrawer(true)}
                    disabled={Boolean(sipStatus) || mutationsDisabled || isAllOrgs}
                    title={isAllOrgs ? "Select an organization first" : undefined}
                    className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-700 shadow-2xs hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Plus className="h-3.5 w-3.5" /> Inbound Trunk
                  </button>
                  <button
                    type="button"
                    onClick={() => setOutTrunkDrawer(true)}
                    disabled={Boolean(sipStatus) || mutationsDisabled || isAllOrgs}
                    title={isAllOrgs ? "Select an organization first" : undefined}
                    className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs font-semibold text-slate-700 shadow-2xs hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Plus className="h-3.5 w-3.5" /> Outbound Trunk
                  </button>
                </>
              )}
              <button
                type="button"
                onClick={() => setRuleDrawer(true)}
                disabled={Boolean(sipStatus) || mutationsDisabled || isAllOrgs}
                title={isAllOrgs ? "Select an organization first" : undefined}
                className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
              >
                <Plus className="h-3.5 w-3.5" /> Dispatch Rule
              </button>
            </div>
          </div>

          {sipStatus && (
            <div className="flex items-center gap-2.5 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-xs text-amber-900">
              <AlertCircle className="h-4 w-4 shrink-0 text-amber-600" />
              {sipStatus}
            </div>
          )}

          <div className={`grid grid-cols-1 gap-6 ${canAdmin ? "lg:grid-cols-3" : ""}`}>
            {/* Inbound Trunks (Admin only) */}
            {canAdmin && (
              <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <Phone className="h-4 w-4 text-indigo-600" />
                <h3 className="text-sm font-semibold text-slate-900">
                  Inbound SIP Trunks ({sipTrunks.length})
                </h3>
              </div>
              {sipTrunks.length === 0 ? (
                <div className="px-6 py-10 text-center text-xs text-slate-500">
                  No SIP inbound trunks configured.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/80">
                  {sipTrunks.map((t, idx) => {
                    const id = String(t.sip_trunk_id || t.sipTrunkId || "");
                    const rowKey = id || `inbound-${t.name || idx}`;
                    const label = String(t.name || id || "Unnamed trunk");
                    const nums = Array.isArray(t.numbers) ? t.numbers : [];
                    const cidrs = Array.isArray(t.allowed_addresses)
                      ? t.allowed_addresses
                      : Array.isArray(t.allowedAddresses)
                        ? t.allowedAddresses
                        : [];
                    return (
                      <div
                        key={rowKey}
                        className="flex items-center justify-between gap-2 px-5 py-3.5 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-semibold text-slate-900">{label}</div>
                          <div className="mt-1 flex flex-wrap gap-1">
                            {nums.map((n) => (
                              <span
                                key={n}
                                className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700"
                              >
                                {n}
                              </span>
                            ))}
                            {cidrs.map((c) => (
                              <span
                                key={c}
                                className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] text-indigo-700"
                              >
                                {c}
                              </span>
                            ))}
                          </div>
                        </div>
                        <button
                          type="button"
                          disabled={!id}
                          onClick={() => id && setDeleteTarget({ kind: "trunk", id, label })}
                          aria-label={`Delete SIP trunk ${label}`}
                          title={id ? "Delete SIP trunk" : "Missing trunk ID"}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
            )}

            {/* Outbound Trunks (Admin only) */}
            {canAdmin && (
              <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <PhoneOutgoing className="h-4 w-4 text-violet-600" />
                <h3 className="text-sm font-semibold text-slate-900">
                  Outbound SIP Trunks ({outboundTrunks.length})
                </h3>
              </div>
              {outboundTrunks.length === 0 ? (
                <div className="px-6 py-10 text-center text-xs text-slate-500">
                  No SIP outbound trunks configured.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/80">
                  {outboundTrunks.map((t, idx) => {
                    const id = String(t.sip_trunk_id || t.sipTrunkId || "");
                    const rowKey = id || `outbound-${t.name || idx}`;
                    const label = String(t.name || id || "Unnamed outbound trunk");
                    const addr = String(t.address || "");
                    const nums = Array.isArray(t.numbers) ? t.numbers : [];
                    return (
                      <div
                        key={rowKey}
                        className="flex items-center justify-between gap-2 px-5 py-3.5 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-semibold text-slate-900">{label}</div>
                          {addr && (
                            <div className="truncate font-mono text-[11px] text-slate-500">
                              {addr}
                            </div>
                          )}
                          {nums.length > 0 && (
                            <div className="mt-1 flex flex-wrap gap-1">
                              {nums.map((n) => (
                                <span
                                  key={n}
                                  className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700"
                                >
                                  {n}
                                </span>
                              ))}
                            </div>
                          )}
                        </div>
                        <button
                          type="button"
                          disabled={!id}
                          onClick={() =>
                            id && setDeleteTarget({ kind: "outbound_trunk", id, label })
                          }
                          aria-label={`Delete outbound SIP trunk ${label}`}
                          title={id ? "Delete outbound SIP trunk" : "Missing trunk ID"}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
            )}

            {/* Dispatch Rules */}
            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
              <div className="flex items-center gap-2 border-b border-slate-200 px-5 py-3.5">
                <Route className="h-4 w-4 text-emerald-600" />
                <h3 className="text-sm font-semibold text-slate-900">
                  SIP Dispatch Rules ({sipRules.length})
                </h3>
              </div>
              {sipRules.length === 0 ? (
                <div className="px-6 py-10 text-center text-xs text-slate-500">
                  No SIP dispatch rules configured.
                </div>
              ) : (
                <div className="divide-y divide-slate-200/80">
                  {sipRules.map((r, idx) => {
                    const id = String(r.sip_dispatch_rule_id || r.sipDispatchRuleId || "");
                    const rowKey = id || `rule-${r.name || idx}`;
                    const label = String(r.name || id || "Unnamed dispatch rule");
                    return (
                      <div
                        key={rowKey}
                        className="flex items-center justify-between gap-2 px-5 py-3.5 text-xs"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-semibold text-slate-900">{label}</div>
                          {id && (
                            <div className="mt-0.5 truncate font-mono text-[11px] text-slate-500">
                              {id}
                            </div>
                          )}
                        </div>
                        <button
                          type="button"
                          disabled={!id}
                          onClick={() => id && setDeleteTarget({ kind: "rule", id, label })}
                          aria-label={`Delete dispatch rule ${label}`}
                          title={id ? "Delete dispatch rule" : "Missing rule ID"}
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600 disabled:opacity-40"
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

          {/* Add Inbound Trunk Drawer (Admin only) */}
          {canAdmin && (
          <SlideOverDrawer
            open={trunkDrawer}
            title="Add Inbound SIP Trunk"
            subtitle="Connect external PSTN phone numbers and carrier CIDRs to LiveKit SIP."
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
                  {busy ? "Creating..." : "Create Inbound Trunk"}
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
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">
                  Allowed Carrier CIDRs (optional, comma-separated)
                </span>
                <input
                  placeholder="54.172.60.0/30, 192.76.120.0/24"
                  value={trunkAllowedAddresses}
                  onChange={(e) => setTrunkAllowedAddresses(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
              </label>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">
                    SIP Auth Username (optional)
                  </span>
                  <input
                    placeholder="sip-user"
                    value={trunkAuthUser}
                    onChange={(e) => setTrunkAuthUser(e.target.value)}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">
                    SIP Auth Password (optional)
                  </span>
                  <input
                    type="password"
                    placeholder="••••••••"
                    value={trunkAuthPass}
                    onChange={(e) => setTrunkAuthPass(e.target.value)}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
              </div>
            </form>
          </SlideOverDrawer>
          )}

          {/* Add Outbound Trunk Drawer (Admin only) */}
          {canAdmin && (
          <SlideOverDrawer
            open={outTrunkDrawer}
            title="Add Outbound SIP Trunk"
            subtitle="Configure a SIP termination trunk for outbound PSTN dialing via LiveKit SIP."
            onClose={() => setOutTrunkDrawer(false)}
            footer={
              <>
                <button
                  type="button"
                  onClick={() => setOutTrunkDrawer(false)}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  form="sip-outbound-trunk-form"
                  disabled={busy}
                  className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  {busy ? "Creating..." : "Create Outbound Trunk"}
                </button>
              </>
            }
          >
            <form
              id="sip-outbound-trunk-form"
              onSubmit={handleCreateOutboundTrunk}
              className="space-y-4"
            >
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">Trunk Name</span>
                <input
                  placeholder="e.g. twilio-outbound"
                  value={outTrunkName}
                  onChange={(e) => setOutTrunkName(e.target.value)}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
                />
              </label>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <label className="block text-xs sm:col-span-2">
                  <span className="font-semibold text-slate-800">SIP Termination Address</span>
                  <input
                    placeholder="my-trunk.pstn.twilio.com"
                    value={outTrunkAddress}
                    onChange={(e) => setOutTrunkAddress(e.target.value)}
                    required
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">Transport</span>
                  <select
                    value={outTrunkTransport}
                    onChange={(e) => setOutTrunkTransport(e.target.value as "udp" | "tcp" | "tls")}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-2.5 font-mono text-xs text-slate-900"
                  >
                    <option value="udp">UDP</option>
                    <option value="tcp">TCP</option>
                    <option value="tls">TLS</option>
                  </select>
                </label>
              </div>
              <label className="block text-xs">
                <span className="font-semibold text-slate-800">
                  Outbound Caller ID Numbers (comma-separated E.164)
                </span>
                <input
                  placeholder="+15551234567"
                  value={outTrunkNumbers}
                  onChange={(e) => setOutTrunkNumbers(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                />
              </label>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">
                    SIP Auth Username (optional)
                  </span>
                  <input
                    placeholder="outbound-user"
                    value={outTrunkAuthUser}
                    onChange={(e) => setOutTrunkAuthUser(e.target.value)}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">
                    SIP Auth Password (optional)
                  </span>
                  <input
                    type="password"
                    placeholder="••••••••"
                    value={outTrunkAuthPass}
                    onChange={(e) => setOutTrunkAuthPass(e.target.value)}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
              </div>
            </form>
          </SlideOverDrawer>
          )}

          {/* Add Dispatch Rule Drawer */}
          <SlideOverDrawer
            open={ruleDrawer}
            title="Add SIP Dispatch Rule"
            subtitle="Route incoming SIP calls into individual LiveKit rooms and claim an agent pod."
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
              {canAdmin && sipTrunks.length > 0 ? (
                <div className="space-y-1.5 text-xs">
                  <span className="block font-semibold text-slate-800">
                    Inbound SIP Trunks{" "}
                    <span className="font-normal text-slate-400">
                      (leave unselected to bind all trunks)
                    </span>
                  </span>
                  <div className="flex flex-wrap gap-1.5">
                    {sipTrunks.map((t, idx) => {
                      const id = String(t.sip_trunk_id || t.sipTrunkId || idx);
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
              ) : (
                <label className="block text-xs">
                  <span className="font-semibold text-slate-800">
                    Trunk IDs (comma-separated)
                  </span>
                  <input
                    value={ruleManualTrunkIds}
                    onChange={(e) => setRuleManualTrunkIds(e.target.value)}
                    placeholder="ST_abc123, ST_def456"
                    required={!isSystemAdmin}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                  <span className="mt-1 block text-[11px] text-slate-500">
                    {canAdmin
                      ? "Enter inbound SIP trunk IDs to scope this rule (optional for global admins)."
                      : "Enter the inbound SIP trunk ID(s) provisioned for your organization by an Org Admin."}
                  </span>
                </label>
              )}
            </form>
          </SlideOverDrawer>

          {/* Place Outbound Call (Dialout) Drawer */}
          <SlideOverDrawer
            open={dialDrawer}
            title="Place Outbound Call (Dialout)"
            subtitle="Claim a warm agent pod and dial an external phone number or SIP URI."
            onClose={() => setDialDrawer(false)}
            footer={
              <>
                <button
                  type="button"
                  onClick={() => setDialDrawer(false)}
                  className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  form="dialout-form"
                  disabled={busy || !dialTargetAgent}
                  className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
                >
                  <PhoneOutgoing className="h-3.5 w-3.5" />
                  {busy ? "Dialing..." : "Start Outbound Call"}
                </button>
              </>
            }
          >
            <form id="dialout-form" onSubmit={handleDialout} className="space-y-4 text-xs">
              {dialError && (
                <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
                  {dialError}
                </div>
              )}
              <label className="block">
                <span className="font-semibold text-slate-800">Voice Agent</span>
                <select
                  value={
                    dialTargetAgent ? `${dialTargetAgent.namespace}/${dialTargetAgent.name}` : ""
                  }
                  onChange={(e) => setDialAgentKey(e.target.value)}
                  required
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900"
                >
                  {agents.map((a) => (
                    <option key={`${a.namespace}/${a.name}`} value={`${a.namespace}/${a.name}`}>
                      {a.name} · {a.namespace} ({a.counts.warm} warm)
                    </option>
                  ))}
                </select>
              </label>

              <label className="block">
                <span className="font-semibold text-slate-800">Outbound Provider</span>
                <select
                  value={dialProvider}
                  onChange={(e) =>
                    setDialProvider(
                      e.target.value as "livekit_sip" | "twilio" | "telnyx" | "sip"
                    )
                  }
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 text-xs text-slate-900"
                >
                  <option value="livekit_sip">LiveKit SIP Bridge (livekit_sip)</option>
                  <option value="twilio">Twilio Programmable Voice (twilio)</option>
                  <option value="telnyx">Telnyx Call Control (telnyx)</option>
                  <option value="sip">Direct Agent SIP / baresip (sip)</option>
                </select>
              </label>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <label className="block">
                  <span className="font-semibold text-slate-800">Destination Number / SIP URI</span>
                  <input
                    value={dialToNumber}
                    onChange={(e) => setDialToNumber(e.target.value)}
                    placeholder="+15551234567"
                    required
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
                <label className="block">
                  <span className="font-semibold text-slate-800">Caller ID (optional)</span>
                  <input
                    value={dialFromNumber}
                    onChange={(e) => setDialFromNumber(e.target.value)}
                    placeholder="+15559876543"
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                  />
                </label>
              </div>

              {dialProvider === "livekit_sip" ? (
                <label className="block">
                  <span className="font-semibold text-slate-800">
                    Outbound SIP Trunk (optional if default trunk exists)
                  </span>
                  {outboundTrunks.length > 0 ? (
                    <select
                      value={dialSipTrunkId}
                      onChange={(e) => setDialSipTrunkId(e.target.value)}
                      className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 font-mono text-xs text-slate-900"
                    >
                      <option value="">Auto-select outbound trunk</option>
                      {outboundTrunks.map((t, idx) => {
                        const id = String(t.sip_trunk_id || t.sipTrunkId || idx);
                        const label = String(t.name || id);
                        return (
                          <option key={id} value={id}>
                            {label} ({id})
                          </option>
                        );
                      })}
                    </select>
                  ) : (
                    <input
                      value={dialSipTrunkId}
                      onChange={(e) => setDialSipTrunkId(e.target.value)}
                      placeholder="ST_..."
                      className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
                    />
                  )}
                </label>
              ) : (
                <label className="block">
                  <span className="font-semibold text-slate-800">
                    Carrier Credentials Secret Set (optional)
                  </span>
                  <select
                    value={dialSecretRef}
                    onChange={(e) => setDialSecretRef(e.target.value)}
                    className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 font-mono text-xs text-slate-900"
                  >
                    <option value="">Default gateway / agent secret</option>
                    {orgSecrets.map((s) => (
                      <option key={s.name} value={s.name}>
                        {s.name}
                      </option>
                    ))}
                  </select>
                </label>
              )}

              <label className="flex cursor-pointer items-center gap-2 font-medium text-slate-700">
                <input
                  type="checkbox"
                  checked={dialRecordSession}
                  onChange={(e) => setDialRecordSession(e.target.checked)}
                  className="rounded border-slate-300 accent-indigo-600"
                />
                Record call audio for this outbound session
              </label>

              <label className="block">
                <span className="font-semibold text-slate-800">
                  Custom Session Context JSON (<code className="font-mono">args.body</code>)
                </span>
                <textarea
                  rows={4}
                  value={dialBodyJson}
                  onChange={(e) => setDialBodyJson(e.target.value)}
                  className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white p-2.5 font-mono text-xs text-slate-900"
                />
              </label>
            </form>
          </SlideOverDrawer>

          <ConfirmDialog
            open={Boolean(deleteTarget)}
            title={`Delete ${
              deleteTarget?.kind === "trunk"
                ? "inbound SIP trunk"
                : deleteTarget?.kind === "outbound_trunk"
                  ? "outbound SIP trunk"
                  : "dispatch rule"
            } '${deleteTarget?.label}'?`}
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
