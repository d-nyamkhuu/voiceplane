import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowRight,
  Building2,
  Gauge,
  Layers,
  Plus,
  Server,
  Shield,
  SlidersHorizontal,
  Trash2
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type AgentResponse,
  type OrgQuotaRecord,
  type PodSummary,
  type ProjectRecord
} from "../api/client";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import { ConfirmDialog, Modal } from "../components/ui";

interface Props {
  isSystemAdmin: boolean;
  canUseDefaultNs?: boolean;
  defaultNamespace: string;
  agents: AgentResponse[];
  pods: PodSummary[];
  onSwitchOrg: (ns: string) => void;
}

async function fetchOrganizationsData(signal: AbortSignal): Promise<{
  projList: ProjectRecord[];
  qMap: Record<string, OrgQuotaRecord>;
}> {
  const [projList, quotaList] = await Promise.all([
    api.listProjects(signal),
    api.listOrgQuotas(signal).catch(() => [] as OrgQuotaRecord[])
  ]);
  const qMap: Record<string, OrgQuotaRecord> = {};
  for (const q of quotaList) qMap[q.namespace] = q;
  return { projList, qMap };
}

function QuotaMeter({
  label,
  used,
  limit,
  unit = ""
}: {
  label: string;
  used: number;
  limit?: number | null;
  unit?: string;
}) {
  const hasLimit = limit !== null && limit !== undefined;
  const pct = hasLimit && limit > 0 ? Math.min(100, Math.round((used / limit) * 100)) : 0;
  const barColor =
    pct >= 90 ? "bg-rose-500" : pct >= 75 ? "bg-amber-500" : "bg-indigo-500";
  const fmtUsed = Number.isInteger(used) ? String(used) : used.toFixed(1);
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between text-[11px] tabular-nums">
        <span className="text-slate-500">{label}</span>
        <span className="font-mono font-medium text-slate-700">
          {fmtUsed}
          {unit}
          {hasLimit ? ` / ${limit}${unit}` : " · ∞"}
        </span>
      </div>
      {hasLimit && (
        <div className="h-1.5 w-full overflow-hidden rounded-full bg-slate-100">
          <div className={`h-full rounded-full transition-all ${barColor}`} style={{ width: `${pct}%` }} />
        </div>
      )}
    </div>
  );
}

export function Organizations({
  isSystemAdmin,
  canUseDefaultNs = true,
  defaultNamespace,
  agents,
  pods,
  onSwitchOrg
}: Props) {
  const toast = useToast();
  const activeNs = getActiveNamespace();
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [quotasByNs, setQuotasByNs] = useState<Record<string, OrgQuotaRecord>>({});
  const [modalOpen, setModalOpen] = useState(false);
  const [projName, setProjName] = useState("");
  const [projNs, setProjNs] = useState("");
  const [nsManuallyEdited, setNsManuallyEdited] = useState(false);
  const [projDesc, setProjDesc] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<ProjectRecord | null>(null);
  const [quotaModalNs, setQuotaModalNs] = useState<{ ns: string; name: string } | null>(null);
  const [qMaxConcurrent, setQMaxConcurrent] = useState("");
  const [qMaxMinutes, setQMaxMinutes] = useState("");
  const [qMaxSessions, setQMaxSessions] = useState("");
  const [qMaxAgents, setQMaxAgents] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const loadReqIdRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);

  const load = useCallback(async () => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    const reqId = ++loadReqIdRef.current;
    try {
      const { projList, qMap } = await fetchOrganizationsData(controller.signal);
      if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
      setProjects(projList);
      setQuotasByNs(qMap);
      setError(null);
    } catch (err) {
      if (
        reqId !== loadReqIdRef.current ||
        controller.signal.aborted ||
        (err instanceof DOMException && err.name === "AbortError")
      ) {
        return;
      }
      setError(formatApiError(err));
    }
  }, []);

  useEffect(() => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    const reqId = ++loadReqIdRef.current;
    void fetchOrganizationsData(controller.signal)
      .then(({ projList, qMap }) => {
        if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
        setProjects(projList);
        setQuotasByNs(qMap);
        setError(null);
      })
      .catch((err) => {
        if (
          reqId !== loadReqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setError(formatApiError(err));
      });
    return () => {
      controller.abort();
      loadReqIdRef.current += 1;
    };
  }, []);

  function openQuotaModal(ns: string, name: string) {
    const existing = quotasByNs[ns];
    setError(null);
    setQuotaModalNs({ ns, name });
    setQMaxConcurrent(
      existing?.maxConcurrentSessions != null ? String(existing.maxConcurrentSessions) : ""
    );
    setQMaxMinutes(existing?.maxMonthlyMinutes != null ? String(existing.maxMonthlyMinutes) : "");
    setQMaxSessions(
      existing?.maxMonthlySessions != null ? String(existing.maxMonthlySessions) : ""
    );
    setQMaxAgents(existing?.maxAgents != null ? String(existing.maxAgents) : "");
  }

  async function handleSaveQuota(e: React.FormEvent) {
    e.preventDefault();
    if (!quotaModalNs) return;
    setBusy(true);
    setError(null);
    const parseOpt = (v: string): number | null => {
      const t = v.trim();
      if (!t) return null;
      const n = Number(t);
      return Number.isFinite(n) && n >= 0 ? Math.floor(n) : null;
    };
    try {
      const saved = await api.updateOrgQuota(quotaModalNs.ns, {
        maxConcurrentSessions: parseOpt(qMaxConcurrent),
        maxMonthlyMinutes: parseOpt(qMaxMinutes),
        maxMonthlySessions: parseOpt(qMaxSessions),
        maxAgents: parseOpt(qMaxAgents)
      });
      setQuotasByNs((prev) => ({ ...prev, [saved.namespace]: saved }));
      setQuotaModalNs(null);
      toast.success(`Updated quotas for '${quotaModalNs.name}'`, quotaModalNs.ns);
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  function openCreateModal() {
    setError(null);
    setProjName("");
    setProjNs("");
    setNsManuallyEdited(false);
    setProjDesc("");
    setModalOpen(true);
  }

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const created = await api.createProject({
        name: projName.trim(),
        namespace: projNs.trim(),
        description: projDesc.trim()
      });
      setModalOpen(false);
      toast.success(
        `Created organization '${created.name}'`,
        `Isolated namespace '${created.namespace}' with NetworkPolicy.`
      );
      window.dispatchEvent(new Event("voiceplane:projects-changed"));
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      const res = await api.deleteProject(deleteTarget.id);
      toast.success(
        `Removed organization '${deleteTarget.name}'`,
        res.namespaceDeleted
          ? `Namespace ${deleteTarget.namespace} is being deleted.`
          : `Namespace ${deleteTarget.namespace} was emptied and kept (not created by Voiceplane).`
      );
      setDeleteTarget(null);
      window.dispatchEvent(new Event("voiceplane:projects-changed"));
      await load();
    } catch (err) {
      toast.error("Failed to remove organization", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  function statsForNs(ns: string) {
    const aCount = agents.filter((a) => a.namespace === ns).length;
    const pCount = pods.filter((p) => p.namespace === ns).length;
    const hasScopedData = activeNs === "*" || activeNs === ns;
    return hasScopedData ? { agents: aCount, pods: pCount } : null;
  }

  const defaultActive = activeNs === defaultNamespace;
  const defaultStats = statsForNs(defaultNamespace);

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="max-w-2xl min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Organizations</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Each Organization maps 1:1 to an isolated Kubernetes Namespace with ingress/egress
            NetworkPolicy, tenant RBAC, and resource quotas managed via{" "}
            <code className="rounded bg-slate-100 px-1 py-0.5">/v1/projects</code>.
          </p>
        </div>
        {isSystemAdmin && (
          <button
            type="button"
            onClick={openCreateModal}
            className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" /> Create Organization
          </button>
        )}
      </div>

      {error && !modalOpen && !quotaModalNs && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {/* Built-in default org card (shown only when user has access to defaultNamespace) */}
        {canUseDefaultNs && (
        <div
          className={`flex flex-col justify-between rounded-xl border bg-white p-5 shadow-2xs transition ${
            defaultActive
              ? "border-indigo-500 ring-1 ring-indigo-500/30"
              : "border-slate-200 hover:border-slate-300"
          }`}
        >
          <div>
            <div className="flex items-start justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2.5">
                <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
                  <Building2 className="h-4 w-4" />
                </div>
                <div className="min-w-0">
                  <div className="truncate text-sm font-semibold text-slate-900">default</div>
                  <div className="truncate font-mono text-[11px] text-slate-500">
                    {defaultNamespace}
                  </div>
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {defaultActive ? (
                  <StatusBadge status="Active" />
                ) : (
                  <span className="whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-600 uppercase">
                    Default
                  </span>
                )}
              </div>
            </div>
            <p className="mt-3 text-xs text-slate-500">
              Primary cluster workload namespace provisioned during Helm chart installation.
            </p>
            {defaultStats && (
              <div className="mt-3 flex items-center gap-3 text-[11px] text-slate-600 tabular-nums">
                <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 font-medium">
                  <Layers className="h-3 w-3 text-slate-400" /> {defaultStats.agents} agents
                </span>
                <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 font-medium">
                  <Server className="h-3 w-3 text-slate-400" /> {defaultStats.pods} pods
                </span>
              </div>
            )}
            {quotasByNs[defaultNamespace] && (
              <div className="mt-3.5 space-y-2 rounded-lg border border-slate-100 bg-slate-50/70 p-2.5">
                <div className="flex items-center justify-between">
                  <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-slate-500 uppercase">
                    <Gauge className="h-3 w-3 text-indigo-500" /> Quotas (
                    {quotasByNs[defaultNamespace].usage.month})
                  </span>
                  {isSystemAdmin && (
                    <button
                      type="button"
                      onClick={() => openQuotaModal(defaultNamespace, "default")}
                      className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-medium text-indigo-600 hover:bg-indigo-50"
                    >
                      <SlidersHorizontal className="h-3 w-3" /> Edit
                    </button>
                  )}
                </div>
                <QuotaMeter
                  label="Active sessions"
                  used={quotasByNs[defaultNamespace].usage.activeSessions}
                  limit={quotasByNs[defaultNamespace].maxConcurrentSessions}
                />
                <QuotaMeter
                  label="Monthly minutes"
                  used={quotasByNs[defaultNamespace].usage.monthlyMinutes}
                  limit={quotasByNs[defaultNamespace].maxMonthlyMinutes}
                  unit="m"
                />
                <QuotaMeter
                  label="Monthly sessions"
                  used={quotasByNs[defaultNamespace].usage.monthlySessions}
                  limit={quotasByNs[defaultNamespace].maxMonthlySessions}
                />
                <QuotaMeter
                  label="Agents"
                  used={quotasByNs[defaultNamespace].usage.agentCount}
                  limit={quotasByNs[defaultNamespace].maxAgents}
                />
              </div>
            )}
          </div>
          <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
            <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700">
              <Shield className="h-3.5 w-3.5" /> NetworkPolicy active
            </span>
            <button
              type="button"
              onClick={() => onSwitchOrg(defaultNamespace)}
              disabled={defaultActive}
              className="inline-flex min-h-[28px] items-center gap-1 rounded px-1.5 text-xs font-semibold text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700 disabled:text-slate-400 disabled:hover:bg-transparent"
            >
              {defaultActive ? "Active Scope" : "Switch Org"}
              {!defaultActive && <ArrowRight className="h-3 w-3" />}
            </button>
          </div>
        </div>
        )}

        {/* Tenant organizations */}
        {projects
          .filter((p) => p.namespace !== defaultNamespace)
          .map((p) => {
            const isActive = activeNs === p.namespace;
            const st = statsForNs(p.namespace);
            return (
              <div
                key={p.id}
                className={`flex flex-col justify-between rounded-xl border bg-white p-5 shadow-2xs transition ${
                  isActive
                    ? "border-indigo-500 ring-1 ring-indigo-500/30"
                    : "border-slate-200 hover:border-slate-300"
                }`}
              >
                <div>
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex min-w-0 items-center gap-2.5">
                      <div
                        className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-lg ${
                          isActive
                            ? "bg-indigo-50 text-indigo-600"
                            : "bg-slate-100 text-slate-700"
                        }`}
                      >
                        <Building2 className="h-4 w-4" />
                      </div>
                      <div className="min-w-0">
                        <div className="truncate text-sm font-semibold text-slate-900">
                          {p.name}
                        </div>
                        <div className="truncate font-mono text-[11px] text-slate-500">
                          {p.namespace}
                        </div>
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      {isActive && <StatusBadge status="Active" />}
                      {isSystemAdmin && (
                        <button
                          type="button"
                          onClick={() => setDeleteTarget(p)}
                          aria-label={`Delete organization ${p.name}`}
                          className="flex h-8 w-8 items-center justify-center rounded-lg text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                          title="Delete organization record"
                        >
                          <Trash2 className="h-4 w-4" />
                        </button>
                      )}
                    </div>
                  </div>
                  <p className="mt-3 text-xs text-slate-500">
                    {p.description || "Isolated multi-tenant Kubernetes namespace."}
                  </p>
                  {st && (
                    <div className="mt-3 flex items-center gap-3 text-[11px] text-slate-600 tabular-nums">
                      <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 font-medium">
                        <Layers className="h-3 w-3 text-slate-400" /> {st.agents} agents
                      </span>
                      <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 font-medium">
                        <Server className="h-3 w-3 text-slate-400" /> {st.pods} pods
                      </span>
                    </div>
                  )}
                  {quotasByNs[p.namespace] && (
                    <div className="mt-3.5 space-y-2 rounded-lg border border-slate-100 bg-slate-50/70 p-2.5">
                      <div className="flex items-center justify-between">
                        <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-slate-500 uppercase">
                          <Gauge className="h-3 w-3 text-indigo-500" /> Quotas (
                          {quotasByNs[p.namespace].usage.month})
                        </span>
                        {isSystemAdmin && (
                          <button
                            type="button"
                            onClick={() => openQuotaModal(p.namespace, p.name)}
                            className="inline-flex min-h-[26px] items-center gap-1 rounded px-1.5 text-[11px] font-medium text-indigo-600 hover:bg-indigo-50"
                          >
                            <SlidersHorizontal className="h-3 w-3" /> Edit
                          </button>
                        )}
                      </div>
                      <QuotaMeter
                        label="Active sessions"
                        used={quotasByNs[p.namespace].usage.activeSessions}
                        limit={quotasByNs[p.namespace].maxConcurrentSessions}
                      />
                      <QuotaMeter
                        label="Monthly minutes"
                        used={quotasByNs[p.namespace].usage.monthlyMinutes}
                        limit={quotasByNs[p.namespace].maxMonthlyMinutes}
                        unit="m"
                      />
                      <QuotaMeter
                        label="Monthly sessions"
                        used={quotasByNs[p.namespace].usage.monthlySessions}
                        limit={quotasByNs[p.namespace].maxMonthlySessions}
                      />
                      <QuotaMeter
                        label="Agents"
                        used={quotasByNs[p.namespace].usage.agentCount}
                        limit={quotasByNs[p.namespace].maxAgents}
                      />
                    </div>
                  )}
                </div>
                <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
                  <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700">
                    <Shield className="h-3.5 w-3.5" /> NetworkPolicy active
                  </span>
                  <button
                    type="button"
                    onClick={() => onSwitchOrg(p.namespace)}
                    disabled={isActive}
                    className="inline-flex min-h-[28px] items-center gap-1 rounded px-1.5 text-xs font-semibold text-indigo-600 hover:bg-indigo-50 hover:text-indigo-700 disabled:text-slate-400 disabled:hover:bg-transparent"
                  >
                    {isActive ? "Active Scope" : "Switch Org"}
                    {!isActive && <ArrowRight className="h-3 w-3" />}
                  </button>
                </div>
              </div>
            );
          })}
      </div>

      <Modal
        open={modalOpen}
        title="Create Organization"
        subtitle="Provisions a dedicated Kubernetes Namespace and pod isolation NetworkPolicy."
        onClose={() => setModalOpen(false)}
        maxWidth="max-w-md"
        footer={
          <>
            <button
              type="button"
              onClick={() => setModalOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="create-org-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Creating..." : "Create Organization"}
            </button>
          </>
        }
      >
        <form id="create-org-form" onSubmit={handleCreate} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Organization Slug</span>
            <input
              placeholder="e.g. team-sales"
              value={projName}
              onChange={(e) => {
                const next = e.target.value;
                setProjName(next);
                if (!nsManuallyEdited) {
                  const slug = next
                    .toLowerCase()
                    .replace(/[^a-z0-9-]+/g, "-")
                    .replace(/^-+|-+$/g, "");
                  setProjNs(slug ? `voiceplane-${slug}` : "");
                }
              }}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Kubernetes Namespace</span>
            <input
              placeholder="e.g. voiceplane-team-sales"
              pattern="^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
              value={projNs}
              onChange={(e) => {
                setProjNs(e.target.value);
                setNsManuallyEdited(true);
              }}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Description (optional)</span>
            <input
              placeholder="e.g. Outbound sales voice bots"
              value={projDesc}
              onChange={(e) => setProjDesc(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
        </form>
      </Modal>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Remove organization '${deleteTarget?.name}'?`}
        description={`Permanently deletes organization '${deleteTarget?.name}': its agents, secrets, sessions, recordings and webhooks, and the Kubernetes namespace ${deleteTarget?.namespace} if Voiceplane created it (a namespace your platform team created is emptied but kept). This cannot be undone.`}
        confirmLabel="Remove Organization"
        busy={busy}
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />

      {/* Edit Organization Usage Quotas Modal */}
      <Modal
        open={Boolean(quotaModalNs)}
        title={quotaModalNs ? `Usage Quotas · ${quotaModalNs.name}` : "Usage Quotas"}
        subtitle={
          quotaModalNs
            ? `Namespace ${quotaModalNs.ns}. Leave any cap empty for unlimited.`
            : undefined
        }
        onClose={() => setQuotaModalNs(null)}
        maxWidth="max-w-md"
        footer={
          <>
            <button
              type="button"
              onClick={() => setQuotaModalNs(null)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="org-quota-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Quotas"}
            </button>
          </>
        }
      >
        <form id="org-quota-form" onSubmit={handleSaveQuota} className="space-y-3.5">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Max Concurrent Sessions</span>
              <input
                type="number"
                min={0}
                placeholder="Unlimited"
                value={qMaxConcurrent}
                onChange={(e) => setQMaxConcurrent(e.target.value)}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
              />
            </label>
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Max Agents</span>
              <input
                type="number"
                min={0}
                placeholder="Unlimited"
                value={qMaxAgents}
                onChange={(e) => setQMaxAgents(e.target.value)}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
              />
            </label>
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Monthly Call Minutes</span>
              <input
                type="number"
                min={0}
                placeholder="Unlimited"
                value={qMaxMinutes}
                onChange={(e) => setQMaxMinutes(e.target.value)}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
              />
            </label>
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Monthly Sessions</span>
              <input
                type="number"
                min={0}
                placeholder="Unlimited"
                value={qMaxSessions}
                onChange={(e) => setQMaxSessions(e.target.value)}
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
              />
            </label>
          </div>
          <p className="text-[11px] text-slate-500">
            Exceeded quotas return HTTP <code className="rounded bg-slate-100 px-1">429</code> with{" "}
            <code className="rounded bg-slate-100 px-1">X-Quota-*</code> headers and emit a{" "}
            <code className="rounded bg-slate-100 px-1">quota.exceeded</code> webhook event.
          </p>
        </form>
      </Modal>
    </div>
  );
}
