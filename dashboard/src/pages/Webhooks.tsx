import React, { useCallback, useEffect, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Plus,
  Send,
  ShieldCheck,
  Trash2
} from "lucide-react";
import {
  api,
  getActiveNamespace,
  type WebhookCreated,
  type WebhookDeliveryRecord,
  type WebhookRecord
} from "../api/client";
import { ConfirmDialog, SlideOverDrawer, type OrgOption } from "../components/ui";

const ALL_EVENTS = [
  "session.started",
  "session.completed",
  "session.error",
  "pool.saturated_429",
  "agent.deployed"
];

interface Props {
  isSystemAdmin: boolean;
  canOperate: boolean;
  organizations: OrgOption[];
}

export function Webhooks({ isSystemAdmin, canOperate, organizations }: Props) {
  const activeNs = getActiveNamespace();
  const [webhooks, setWebhooks] = useState<WebhookRecord[]>([]);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [whName, setWhName] = useState("");
  const [whUrl, setWhUrl] = useState("");
  const [whNamespace, setWhNamespace] = useState(activeNs);
  const [whEvents, setWhEvents] = useState<string[]>([
    "session.started",
    "session.completed",
    "session.error"
  ]);
  const [createdWh, setCreatedWh] = useState<WebhookCreated | null>(null);
  const [copiedSecret, setCopiedSecret] = useState(false);
  const [activeDeliveriesWh, setActiveDeliveriesWh] = useState<string | null>(null);
  const [deliveries, setDeliveries] = useState<WebhookDeliveryRecord[]>([]);
  const [deleteTarget, setDeleteTarget] = useState<WebhookRecord | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setWebhooks(await api.listWebhooks());
      setError(null);
    } catch (err) {
      setError(String(err));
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
    setBusy(true);
    setError(null);
    try {
      const res = await api.createWebhook({
        name: whName.trim(),
        url: whUrl.trim(),
        events: whEvents.length > 0 ? whEvents : ALL_EVENTS,
        namespace: whNamespace || activeNs
      });
      setCreatedWh(res);
      setCopiedSecret(false);
      setWhName("");
      setWhUrl("");
      setDrawerOpen(false);
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleTestWebhook(id: string) {
    setNotice(null);
    try {
      const r = await api.testWebhook(id);
      setNotice(
        r.success
          ? `Test webhook delivered successfully (HTTP ${r.statusCode}).`
          : `Test webhook failed: ${r.error || `HTTP ${r.statusCode}`}`
      );
      if (activeDeliveriesWh === id) {
        setDeliveries(await api.listWebhookDeliveries(id).catch(() => []));
      }
    } catch (err) {
      setNotice(`Test failed: ${String(err)}`);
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

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteWebhook(deleteTarget.id);
      setDeleteTarget(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function copySecret() {
    if (!createdWh) return;
    await navigator.clipboard.writeText(createdWh.secret);
    setCopiedSecret(true);
    setTimeout(() => setCopiedSecret(false), 1800);
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">
            Signed Event Webhooks
          </h1>
          <p className="mt-0.5 text-xs text-slate-500">
            HMAC-SHA256 signed lifecycle notifications with per-endpoint delivery logs for{" "}
            <code className="rounded bg-slate-100 px-1.5 py-0.5 text-slate-700">{activeNs}</code>.
          </p>
        </div>
        {canOperate && (
          <button
            onClick={() => {
              setError(null);
              setWhNamespace(activeNs);
              setDrawerOpen(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" /> Add Webhook
          </button>
        )}
      </div>

      {/* One-time Signing Secret Banner (matching Polar Ref 3) */}
      {createdWh && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3">
          <div className="flex items-start gap-2.5">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
            <div>
              <div className="text-xs font-semibold text-slate-900">
                Signing Secret (X-Pipecat-Webhook-Signature)
              </div>
              <div className="text-[11px] text-slate-600">
                Copy this secret now. It is only shown once.
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <code className="rounded-lg border border-emerald-200 bg-white px-3 py-1.5 font-mono text-xs text-slate-800">
              {createdWh.secret}
            </code>
            <button
              onClick={copySecret}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              {copiedSecret ? (
                <Check className="h-3.5 w-3.5 text-emerald-600" />
              ) : (
                <Copy className="h-3.5 w-3.5" />
              )}
              {copiedSecret ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}

      {notice && (
        <div className="rounded-xl border border-indigo-200 bg-indigo-50 px-4 py-3 text-xs text-indigo-800">
          {notice}
        </div>
      )}

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {/* Webhooks Table */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="border-b border-slate-200 px-5 py-3.5">
          <h2 className="text-sm font-semibold text-slate-900">Webhooks ({webhooks.length})</h2>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
              <tr>
                <th className="px-4 py-3">Label</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Endpoint URL</th>
                <th className="px-4 py-3">Scope</th>
                <th className="px-4 py-3">Events</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/80">
              {webhooks.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-6 py-12 text-center text-slate-500">
                    No event webhooks configured yet. Click <strong>Add Webhook</strong> to subscribe
                    to session and pool lifecycle events.
                  </td>
                </tr>
              ) : (
                webhooks.map((w) => {
                  const isOpen = activeDeliveriesWh === w.id;
                  return (
                    <React.Fragment key={w.id}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="px-4 py-3.5">
                          <button
                            onClick={() => handleToggleDeliveries(w.id)}
                            className="inline-flex items-center gap-1.5 font-semibold text-slate-900 hover:text-indigo-700"
                          >
                            {isOpen ? (
                              <ChevronDown className="h-3.5 w-3.5 text-slate-400" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5 text-slate-400" />
                            )}
                            {w.name}
                          </button>
                        </td>
                        <td className="px-4 py-3.5">
                          <span
                            className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                              w.isActive
                                ? "bg-emerald-50 text-emerald-700 ring-1 ring-inset ring-emerald-200"
                                : "bg-slate-100 text-slate-600"
                            }`}
                          >
                            {w.isActive ? "Active" : "Paused"}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <span className="inline-block max-w-xs truncate rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                            {w.url}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <span className="rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-[11px] text-indigo-700">
                            {w.namespace === "*" ? "* (all)" : w.namespace}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <div className="flex flex-wrap gap-1">
                            {w.events.map((ev) => (
                              <span
                                key={ev}
                                className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[10px] text-slate-700"
                              >
                                {ev}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td className="px-4 py-3.5 text-right">
                          <div className="inline-flex items-center gap-1.5">
                            {canOperate && (
                              <button
                                onClick={() => handleTestWebhook(w.id)}
                                className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                              >
                                <Send className="h-3 w-3" /> Test
                              </button>
                            )}
                            <button
                              onClick={() => handleToggleDeliveries(w.id)}
                              className={`rounded-lg border px-2.5 py-1 text-xs font-medium ${
                                isOpen
                                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                              }`}
                            >
                              Logs
                            </button>
                            {canOperate && (
                              <button
                                onClick={() => setDeleteTarget(w)}
                                className="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                                title="Delete webhook"
                              >
                                <Trash2 className="h-3.5 w-3.5" />
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>

                      {isOpen && (
                        <tr className="bg-slate-50/70">
                          <td colSpan={6} className="px-6 py-4">
                            <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                              <div className="border-b border-slate-200 bg-slate-50/80 px-4 py-2 text-xs font-semibold text-slate-800">
                                Recent Deliveries
                              </div>
                              {deliveries.length === 0 ? (
                                <div className="px-4 py-6 text-center text-xs text-slate-500">
                                  No deliveries recorded yet. Click <strong>Test</strong> to send a
                                  signed ping event.
                                </div>
                              ) : (
                                <table className="w-full text-left text-xs">
                                  <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                                    <tr>
                                      <th className="px-4 py-2 font-medium">HTTP Status</th>
                                      <th className="px-4 py-2 font-medium">Event Type</th>
                                      <th className="px-4 py-2 font-medium">Details</th>
                                      <th className="px-4 py-2 font-medium">Timestamp</th>
                                    </tr>
                                  </thead>
                                  <tbody className="divide-y divide-slate-100 font-mono text-[11px]">
                                    {deliveries.map((d) => (
                                      <tr key={d.id}>
                                        <td className="px-4 py-2">
                                          <span
                                            className={`rounded-md px-2 py-0.5 font-semibold ${
                                              d.success
                                                ? "bg-emerald-50 text-emerald-700"
                                                : "bg-rose-50 text-rose-700"
                                            }`}
                                          >
                                            {d.statusCode || "ERR"} {d.success ? "OK" : "FAIL"}
                                          </span>
                                        </td>
                                        <td className="px-4 py-2 text-slate-800">{d.eventType}</td>
                                        <td className="px-4 py-2 text-slate-500">
                                          {d.error || "Delivered"}
                                        </td>
                                        <td className="px-4 py-2 text-slate-500 tabular-nums">
                                          {new Date(d.createdAt).toLocaleString()}
                                        </td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              )}
                            </div>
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

      {/* Create Event Webhook Slide-Over Drawer (matching Polar Ref 3) */}
      <SlideOverDrawer
        open={drawerOpen}
        title="Create Event Webhook"
        subtitle="Subscribe an HTTPS endpoint to real-time voice platform events."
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
              form="create-webhook-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Creating..." : "Create Webhook"}
            </button>
          </>
        }
      >
        <form id="create-webhook-form" onSubmit={handleCreateWebhook} className="space-y-4">
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Label</span>
            <input
              placeholder="e.g. pagerduty-alerts"
              value={whName}
              onChange={(e) => setWhName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Endpoint URL</span>
            <input
              type="url"
              placeholder="https://example.com/webhooks/pipecat"
              value={whUrl}
              onChange={(e) => setWhUrl(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Organization / Namespace Scope</span>
            <select
              value={whNamespace}
              onChange={(e) => setWhNamespace(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            >
              {isSystemAdmin && <option value="*">* (all organizations)</option>}
              {organizations.map((org) => (
                <option key={org.namespace} value={org.namespace}>
                  {org.label}
                </option>
              ))}
              {activeNs !== "*" && !organizations.some((o) => o.namespace === activeNs) && (
                <option value={activeNs}>{activeNs}</option>
              )}
            </select>
          </label>

          <div className="space-y-2 text-xs">
            <div className="font-semibold text-slate-800">Subscribed Events</div>
            <div className="flex flex-wrap gap-2">
              {ALL_EVENTS.map((ev) => {
                const selected = whEvents.includes(ev);
                return (
                  <button
                    type="button"
                    key={ev}
                    onClick={() => toggleEvent(ev)}
                    className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 font-mono text-[11px] font-medium transition ${
                      selected
                        ? "border-indigo-600 bg-indigo-50 text-indigo-700"
                        : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                    }`}
                  >
                    <span
                      className={`flex h-3.5 w-3.5 items-center justify-center rounded-full ${
                        selected ? "bg-indigo-600 text-white" : "border border-slate-300 bg-white"
                      }`}
                    >
                      {selected && <Check className="h-2.5 w-2.5" />}
                    </span>
                    {ev}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex items-start gap-2.5 rounded-xl border border-indigo-200 bg-indigo-50/70 p-3.5 text-xs text-slate-700">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-indigo-600" />
            <div>
              <div className="font-semibold text-slate-900">HMAC-SHA256 verification</div>
              <p className="mt-0.5 text-[11px] leading-relaxed text-slate-600">
                Every outbound request is signed with your one-time secret in the{" "}
                <code className="rounded bg-white px-1 py-0.5">X-Pipecat-Webhook-Signature</code>{" "}
                header.
              </p>
            </div>
          </div>
        </form>
      </SlideOverDrawer>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete webhook '${deleteTarget?.name}'?`}
        description={`Events will no longer be delivered to ${deleteTarget?.url}.`}
        confirmLabel="Delete Webhook"
        busy={busy}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
