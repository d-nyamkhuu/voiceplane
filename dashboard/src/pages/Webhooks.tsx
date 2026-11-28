import React, { useRef, useState } from "react";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Plus,
  RefreshCw,
  Send,
  ShieldCheck,
  Trash2,
  Webhook
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type WebhookCreated,
  type WebhookDeliveryRecord,
  type WebhookRecord
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  ConfirmDialog,
  CopyChip,
  EmptyState,
  OneTimeSecretModal,
  ScopeGuardBanner,
  SlideOverDrawer,
  TableSkeleton,
  formatShortDateTime,
  type OrgOption
} from "../components/ui";
import { useResource } from "../hooks/useResource";

const ALL_EVENTS = [
  "session.started",
  "session.completed",
  "session.error",
  "pool.saturated_429",
  "quota.exceeded",
  "agent.deployed"
];

interface Props {
  isSystemAdmin: boolean;
  canOperate: boolean;
  organizations: OrgOption[];
  onSwitchOrg: (ns: string) => void;
}

export function Webhooks({ isSystemAdmin, canOperate, organizations, onSwitchOrg }: Props) {
  const toast = useToast();
  const activeNs = getActiveNamespace();
  const isAllOrgs = activeNs === "*";

  const {
    data: webhooks,
    loading,
    error,
    setError,
    reload: load
  } = useResource(() => api.listWebhooks(), [] as WebhookRecord[]);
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
  const [activeDeliveriesWh, setActiveDeliveriesWh] = useState<string | null>(null);
  const [deliveries, setDeliveries] = useState<WebhookDeliveryRecord[]>([]);
  const deliveriesReqIdRef = useRef(0);
  const [testingId, setTestingId] = useState<string | null>(null);
  const [retryingDeliveryId, setRetryingDeliveryId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<WebhookRecord | null>(null);
  const [busy, setBusy] = useState(false);
  const addDisabled = isAllOrgs && !isSystemAdmin;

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
      setWhName("");
      setWhUrl("");
      setDrawerOpen(false);
      toast.success(`Created webhook '${res.name}'`);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleTestWebhook(id: string) {
    setTestingId(id);
    try {
      const r = await api.testWebhook(id);
      if (r.success) {
        toast.success("Test webhook delivered", `Endpoint responded with HTTP ${r.statusCode}.`);
      } else {
        toast.error("Test webhook failed", r.error || `HTTP ${r.statusCode}`);
      }
      if (activeDeliveriesWh === id) {
        try {
          setDeliveries(await api.listWebhookDeliveries(id));
        } catch (err) {
          toast.error("Failed to refresh deliveries", formatApiError(err));
        }
      }
    } catch (err) {
      toast.error("Test failed", formatApiError(err));
    } finally {
      setTestingId(null);
    }
  }

  async function handleToggleDeliveries(id: string) {
    const reqId = ++deliveriesReqIdRef.current;
    if (activeDeliveriesWh === id) {
      setActiveDeliveriesWh(null);
      setDeliveries([]);
      return;
    }
    setActiveDeliveriesWh(id);
    setDeliveries([]);
    try {
      const list = await api.listWebhookDeliveries(id);
      if (reqId === deliveriesReqIdRef.current) {
        setDeliveries(list);
      }
    } catch (err) {
      if (reqId === deliveriesReqIdRef.current) {
        toast.error("Failed to load deliveries", formatApiError(err));
      }
    }
  }

  async function handleRetryDelivery(webhookId: string, deliveryId: string) {
    setRetryingDeliveryId(deliveryId);
    try {
      const updated = await api.retryWebhookDelivery(webhookId, deliveryId);
      setDeliveries((prev) => prev.map((d) => (d.id === deliveryId ? updated : d)));
      if (updated.success) {
        toast.success("Delivery retry succeeded", `HTTP ${updated.statusCode || 200}`);
      } else {
        toast.info(
          "Delivery retry queued",
          "Re-queued for background delivery; refresh logs shortly to check the result."
        );
      }
      try {
        setDeliveries(await api.listWebhookDeliveries(webhookId));
      } catch (err) {
        toast.error("Failed to refresh deliveries", formatApiError(err));
      }
    } catch (err) {
      toast.error("Retry failed", formatApiError(err));
    } finally {
      setRetryingDeliveryId(null);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteWebhook(deleteTarget.id);
      toast.success(`Deleted webhook '${deleteTarget.name}'`);
      setDeleteTarget(null);
      await load();
    } catch (err) {
      toast.error("Delete failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      {isAllOrgs && !isSystemAdmin && (
        <ScopeGuardBanner
          message="Select an organization to manage webhooks."
          organizations={organizations}
          onSwitchOrg={onSwitchOrg}
        />
      )}

      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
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
            type="button"
            disabled={addDisabled}
            title={addDisabled ? "Select a specific organization to add a webhook" : undefined}
            onClick={() => {
              if (addDisabled) return;
              setError(null);
              setWhNamespace(activeNs);
              setDrawerOpen(true);
            }}
            className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-40"
          >
            <Plus className="h-4 w-4" /> Add Webhook
          </button>
        )}
      </div>

      {error && !drawerOpen && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {/* Webhooks Table */}
      {loading ? (
        <TableSkeleton rows={3} cols={6} />
      ) : webhooks.length === 0 ? (
        <EmptyState
          icon={Webhook}
          title="No event webhooks configured yet"
          description="Subscribe an HTTPS endpoint to receive HMAC-SHA256 signed session and pool lifecycle events."
          action={
            canOperate && !addDisabled ? (
              <button
                type="button"
                onClick={() => {
                  setError(null);
                  setWhNamespace(activeNs);
                  setDrawerOpen(true);
                }}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                <Plus className="h-3.5 w-3.5" /> Add Webhook
              </button>
            ) : undefined
          }
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="border-b border-slate-200 px-5 py-3.5">
            <h2 className="text-sm font-semibold text-slate-900">Webhooks ({webhooks.length})</h2>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="whitespace-nowrap px-4 py-3">Label</th>
                  <th className="whitespace-nowrap px-4 py-3">Status</th>
                  <th className="whitespace-nowrap px-4 py-3">Endpoint URL</th>
                  <th className="whitespace-nowrap px-4 py-3">Scope</th>
                  <th className="whitespace-nowrap px-4 py-3">Events</th>
                  <th className="whitespace-nowrap px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {webhooks.map((w) => {
                  const isOpen = activeDeliveriesWh === w.id;
                  const isTesting = testingId === w.id;
                  return (
                    <React.Fragment key={w.id}>
                      <tr className="transition hover:bg-slate-50/70">
                        <td className="whitespace-nowrap px-4 py-3.5">
                          <button
                            type="button"
                            onClick={() => void handleToggleDeliveries(w.id)}
                            aria-expanded={isOpen}
                            className="inline-flex min-h-[26px] items-center gap-1.5 whitespace-nowrap font-semibold text-slate-900 hover:text-indigo-700"
                          >
                            {isOpen ? (
                              <ChevronDown className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5 shrink-0 text-slate-400" />
                            )}
                            {w.name}
                          </button>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3.5">
                          <StatusBadge status={w.isActive ? "Active" : "Paused"} />
                        </td>
                        <td className="px-4 py-3.5">
                          <CopyChip value={w.url} maxWidthClass="max-w-[260px]" />
                        </td>
                        <td className="whitespace-nowrap px-4 py-3.5">
                          <span className="whitespace-nowrap rounded-md bg-indigo-50 px-2 py-0.5 font-mono text-[11px] text-indigo-700">
                            {w.namespace === "*" ? "* (all)" : w.namespace}
                          </span>
                        </td>
                        <td className="px-4 py-3.5">
                          <div className="flex flex-wrap gap-1">
                            {w.events.map((ev) => (
                              <span
                                key={ev}
                                className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700"
                              >
                                {ev}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3.5 text-right">
                          <div className="inline-flex items-center gap-1.5">
                            {canOperate && (
                              <button
                                type="button"
                                disabled={isTesting}
                                onClick={() => void handleTestWebhook(w.id)}
                                className="inline-flex h-7 items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-50"
                              >
                                {isTesting ? (
                                  <RefreshCw className="h-3 w-3 animate-spin" />
                                ) : (
                                  <Send className="h-3 w-3" />
                                )}
                                {isTesting ? "Sending" : "Test"}
                              </button>
                            )}
                            <button
                              type="button"
                              onClick={() => void handleToggleDeliveries(w.id)}
                              className={`h-7 rounded-lg border px-2.5 text-xs font-medium ${
                                isOpen
                                  ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
                              }`}
                            >
                              Logs
                            </button>
                            {canOperate && (
                              <button
                                type="button"
                                onClick={() => setDeleteTarget(w)}
                                aria-label={`Delete webhook ${w.name}`}
                                className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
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
                                      <th className="px-4 py-2 font-medium">Attempts</th>
                                      <th className="px-4 py-2 font-medium">Details</th>
                                      <th className="px-4 py-2 font-medium">Timestamp</th>
                                      {canOperate && (
                                        <th className="px-4 py-2 text-right font-medium">Action</th>
                                      )}
                                    </tr>
                                  </thead>
                                  <tbody className="divide-y divide-slate-100 font-mono text-[11px]">
                                    {deliveries.map((d) => {
                                      const isRetrying = retryingDeliveryId === d.id;
                                      return (
                                        <tr key={d.id}>
                                          <td className="whitespace-nowrap px-4 py-2">
                                            <StatusBadge
                                              status={d.success ? "success" : "error"}
                                              label={`${d.statusCode || "ERR"} ${d.success ? "OK" : "FAIL"}`}
                                            />
                                          </td>
                                          <td className="whitespace-nowrap px-4 py-2 text-slate-800">
                                            {d.eventType}
                                          </td>
                                          <td className="whitespace-nowrap px-4 py-2 text-slate-600 tabular-nums">
                                            {d.attempts ?? 1}
                                          </td>
                                          <td className="px-4 py-2 text-slate-500">
                                            {d.error || "Delivered"}
                                          </td>
                                          <td className="whitespace-nowrap px-4 py-2 text-slate-500 tabular-nums">
                                            {formatShortDateTime(d.createdAt)}
                                          </td>
                                          {canOperate && (
                                            <td className="whitespace-nowrap px-4 py-2 text-right font-sans">
                                              {!d.success && (
                                                <button
                                                  type="button"
                                                  disabled={isRetrying}
                                                  onClick={() => void handleRetryDelivery(w.id, d.id)}
                                                  className="inline-flex h-6 items-center gap-1 rounded-md border border-slate-200 bg-white px-2 text-[11px] font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700 disabled:opacity-50"
                                                >
                                                  <RefreshCw
                                                    className={`h-3 w-3 ${isRetrying ? "animate-spin" : ""}`}
                                                  />
                                                  {isRetrying ? "Retrying" : "Retry"}
                                                </button>
                                              )}
                                            </td>
                                          )}
                                        </tr>
                                      );
                                    })}
                                  </tbody>
                                </table>
                              )}
                            </div>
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

      {/* One-Time Signing Secret Reveal Modal */}
      <OneTimeSecretModal
        open={Boolean(createdWh)}
        title={`Webhook '${createdWh?.name || ""}' Created`}
        subtitle="Verify requests using the X-Voiceplane-Webhook-Signature HMAC-SHA256 header."
        secretLabel="Signing Secret"
        secretValue={createdWh?.secret || ""}
        onClose={() => setCreatedWh(null)}
      />

      {/* Create Event Webhook Slide-Over Drawer */}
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
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Label</span>
            <input
              placeholder="e.g. pagerduty-alerts"
              value={whName}
              onChange={(e) => setWhName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Endpoint URL</span>
            <input
              type="url"
              placeholder="https://example.com/webhooks/voiceplane"
              value={whUrl}
              onChange={(e) => setWhUrl(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Organization / Namespace Scope</span>
            <select
              value={whNamespace}
              onChange={(e) => setWhNamespace(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white py-2 pl-3 font-mono text-xs text-slate-900"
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
                <code className="rounded bg-white px-1 py-0.5">X-Voiceplane-Webhook-Signature</code>{" "}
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
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
