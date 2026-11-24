import React, { useCallback, useEffect, useState } from "react";
import { ArrowRight, Building2, CheckCircle2, Plus, Shield, Trash2 } from "lucide-react";
import { api, getActiveNamespace, type ProjectRecord } from "../api/client";
import { ConfirmDialog, Modal } from "../components/ui";

interface Props {
  isSystemAdmin: boolean;
  defaultNamespace: string;
  onSwitchOrg: (ns: string) => void;
}

export function Organizations({ isSystemAdmin, defaultNamespace, onSwitchOrg }: Props) {
  const activeNs = getActiveNamespace();
  const [projects, setProjects] = useState<ProjectRecord[]>([]);
  const [modalOpen, setModalOpen] = useState(false);
  const [projName, setProjName] = useState("");
  const [projNs, setProjNs] = useState("");
  const [projDesc, setProjDesc] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<ProjectRecord | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setProjects(await api.listProjects());
      setError(null);
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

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
      setProjName("");
      setProjNs("");
      setProjDesc("");
      setModalOpen(false);
      setNotice(
        `Created organization '${created.name}' with isolated Kubernetes namespace '${created.namespace}' and NetworkPolicy.`
      );
      window.dispatchEvent(new Event("pipecat:projects-changed"));
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteProject(deleteTarget.id);
      setDeleteTarget(null);
      window.dispatchEvent(new Event("pipecat:projects-changed"));
      await load();
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Organizations</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Each Organization maps 1:1 to an isolated Kubernetes Namespace with ingress/egress
            NetworkPolicy and <code className="rounded bg-slate-100 px-1 py-0.5">/v1/organizations/&#123;org&#125;/*</code>{" "}
            SDK compatibility.
          </p>
        </div>
        {isSystemAdmin && (
          <button
            onClick={() => {
              setError(null);
              setModalOpen(true);
            }}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" /> Create Organization
          </button>
        )}
      </div>

      {notice && (
        <div className="flex items-center gap-2 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-xs font-medium text-emerald-800">
          <CheckCircle2 className="h-4 w-4 shrink-0 text-emerald-600" />
          {notice}
        </div>
      )}

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
        {/* Built-in default org card */}
        <div className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs">
          <div>
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2.5">
                <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-indigo-50 text-indigo-600">
                  <Building2 className="h-4 w-4" />
                </div>
                <div>
                  <div className="text-sm font-semibold text-slate-900">default</div>
                  <div className="font-mono text-[11px] text-slate-500">{defaultNamespace}</div>
                </div>
              </div>
              <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[10px] font-semibold text-slate-600 uppercase">
                Default
              </span>
            </div>
            <p className="mt-3 text-xs text-slate-500">
              Primary cluster workload namespace provisioned during Helm chart installation.
            </p>
          </div>
          <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
            <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700">
              <Shield className="h-3.5 w-3.5" /> NetworkPolicy active
            </span>
            <button
              onClick={() => onSwitchOrg(defaultNamespace)}
              disabled={activeNs === defaultNamespace}
              className="inline-flex items-center gap-1 text-xs font-semibold text-indigo-600 hover:text-indigo-700 disabled:text-slate-400"
            >
              {activeNs === defaultNamespace ? "Active Scope" : "Switch Org"}
              {activeNs !== defaultNamespace && <ArrowRight className="h-3 w-3" />}
            </button>
          </div>
        </div>

        {/* Tenant organizations */}
        {projects
          .filter((p) => p.namespace !== defaultNamespace)
          .map((p) => (
            <div
              key={p.id}
              className="flex flex-col justify-between rounded-xl border border-slate-200 bg-white p-5 shadow-2xs"
            >
              <div>
                <div className="flex items-start justify-between gap-2">
                  <div className="flex items-center gap-2.5">
                    <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-100 text-slate-700">
                      <Building2 className="h-4 w-4" />
                    </div>
                    <div>
                      <div className="text-sm font-semibold text-slate-900">{p.name}</div>
                      <div className="font-mono text-[11px] text-slate-500">{p.namespace}</div>
                    </div>
                  </div>
                  {isSystemAdmin && (
                    <button
                      onClick={() => setDeleteTarget(p)}
                      className="rounded-lg p-1.5 text-slate-400 hover:bg-rose-50 hover:text-rose-600"
                      title="Delete organization record"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  )}
                </div>
                <p className="mt-3 text-xs text-slate-500">
                  {p.description || "Isolated multi-tenant Kubernetes namespace."}
                </p>
              </div>
              <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3">
                <span className="inline-flex items-center gap-1 text-[11px] font-medium text-emerald-700">
                  <Shield className="h-3.5 w-3.5" /> NetworkPolicy active
                </span>
                <button
                  onClick={() => onSwitchOrg(p.namespace)}
                  disabled={activeNs === p.namespace}
                  className="inline-flex items-center gap-1 text-xs font-semibold text-indigo-600 hover:text-indigo-700 disabled:text-slate-400"
                >
                  {activeNs === p.namespace ? "Active Scope" : "Switch Org"}
                  {activeNs !== p.namespace && <ArrowRight className="h-3 w-3" />}
                </button>
              </div>
            </div>
          ))}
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
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Organization Slug</span>
            <input
              placeholder="e.g. team-sales"
              value={projName}
              onChange={(e) => {
                setProjName(e.target.value);
                if (!projNs) setProjNs(`pipecat-${e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, "-")}`);
              }}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Kubernetes Namespace</span>
            <input
              placeholder="e.g. pipecat-sales"
              pattern="^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
              value={projNs}
              onChange={(e) => setProjNs(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Description (optional)</span>
            <input
              placeholder="e.g. Outbound sales voice bots"
              value={projDesc}
              onChange={(e) => setProjDesc(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        </form>
      </Modal>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Remove organization '${deleteTarget?.name}'?`}
        description={`Removes organization '${deleteTarget?.name}' (${deleteTarget?.namespace}) from the control-plane directory. Existing Kubernetes resources remain intact until deleted.`}
        confirmLabel="Remove Organization"
        busy={busy}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
