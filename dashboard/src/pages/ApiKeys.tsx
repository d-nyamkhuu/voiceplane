import React, { useCallback, useEffect, useState } from "react";
import { Check, Copy, Key, Plus, ShieldCheck } from "lucide-react";
import {
  api,
  getActiveNamespace,
  type ApiKeyCreated,
  type ApiKeyRecord,
  type UserRole
} from "../api/client";
import type { RoleCapabilities } from "../auth/permissions";
import {
  ConfirmDialog,
  Modal,
  OrgChipsPicker,
  RoleSelectorCards,
  type OrgOption
} from "../components/ui";

interface Props {
  organizations: OrgOption[];
  caps: RoleCapabilities;
}

export function ApiKeys({ organizations, caps }: Props) {
  const { isSystemAdmin, canAdmin, canOperate } = caps;
  const activeNs = getActiveNamespace();
  const initialSelectedNs =
    activeNs === "*" ? (isSystemAdmin ? ["*"] : organizations[0] ? [organizations[0].namespace] : []) : [activeNs];

  const [keys, setKeys] = useState<ApiKeyRecord[]>([]);
  const [modalOpen, setModalOpen] = useState(false);
  const [name, setName] = useState("");
  const [keyType, setKeyType] = useState<"public" | "private">("public");
  const [role, setRole] = useState<UserRole>("operator");
  const [selectedOrgs, setSelectedOrgs] = useState<string[]>(initialSelectedNs);
  const [expiresInDays, setExpiresInDays] = useState("");
  const [createdKey, setCreatedKey] = useState<ApiKeyCreated | null>(null);
  const [copied, setCopied] = useState(false);
  const [revokeTarget, setRevokeTarget] = useState<ApiKeyRecord | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setKeys(await api.listApiKeys());
      setError(null);
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  function openCreateModal() {
    setError(null);
    setName("");
    setKeyType("public");
    setRole("operator");
    setExpiresInDays("");
    setSelectedOrgs(
      activeNs === "*"
        ? isSystemAdmin
          ? ["*"]
          : organizations[0]
            ? [organizations[0].namespace]
            : []
        : [activeNs]
    );
    setModalOpen(true);
  }

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const created = await api.createApiKey({
        name: name.trim(),
        keyType,
        role,
        expiresInDays: expiresInDays ? Number(expiresInDays) : null,
        allowedNamespaces: selectedOrgs.length > 0 ? selectedOrgs : undefined
      });
      setCreatedKey(created);
      setCopied(false);
      setModalOpen(false);
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmRevoke() {
    if (!revokeTarget) return;
    setBusy(true);
    try {
      await api.revokeApiKey(revokeTarget.id);
      setRevokeTarget(null);
      await load();
    } finally {
      setBusy(false);
    }
  }

  async function copyKey() {
    if (!createdKey) return;
    await navigator.clipboard.writeText(createdKey.key);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">API Keys</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Use public (<code className="rounded bg-slate-100 px-1 py-0.5">pk_</code>) keys in
            client apps for <code className="rounded bg-slate-100 px-1 py-0.5">/v1/public/*</code>{" "}
            and private (<code className="rounded bg-slate-100 px-1 py-0.5">sk_</code>) keys on
            your servers, CLI, and CI/CD.
          </p>
        </div>
        {canOperate && (
          <button
            onClick={openCreateModal}
            className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" /> Create API Key
          </button>
        )}
      </div>

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {createdKey && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3.5">
          <div className="flex items-start gap-2.5">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-emerald-600" />
            <div>
              <div className="text-xs font-semibold text-slate-900">
                API Key Created — Copy now!
              </div>
              <div className="text-[11px] text-slate-600">
                This secret will never be shown again.
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <code className="max-w-md overflow-x-auto rounded-lg border border-emerald-200 bg-white px-3 py-1.5 font-mono text-xs text-slate-900">
              {createdKey.key}
            </code>
            <button
              onClick={copyKey}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-700"
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}

      {/* API Keys Table (matching Polar Ref 5) */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
              <tr>
                <th className="px-4 py-3">Name</th>
                <th className="px-4 py-3">Key Prefix</th>
                <th className="px-4 py-3">Type</th>
                <th className="px-4 py-3">Role</th>
                <th className="px-4 py-3">Allowed Namespaces</th>
                <th className="px-4 py-3">Last Used</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/80">
              {keys.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-6 py-12 text-center text-slate-500">
                    <Key className="mx-auto mb-2 h-6 w-6 text-slate-300" />
                    No API keys created yet. Click <strong>Create API Key</strong> to generate one.
                  </td>
                </tr>
              ) : (
                keys.map((k) => (
                  <tr key={k.id} className="transition hover:bg-slate-50/70">
                    <td className="px-4 py-3.5 font-semibold text-slate-900">{k.name}</td>
                    <td className="px-4 py-3.5">
                      <span className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                        {k.keyPrefix}••••
                      </span>
                    </td>
                    <td className="px-4 py-3.5">
                      <span className="rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 uppercase">
                        {k.keyType}
                      </span>
                    </td>
                    <td className="px-4 py-3.5">
                      <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700">
                        {k.role === "system_admin"
                          ? "System Admin"
                          : k.role === "admin"
                            ? "Org Admin"
                            : k.role}
                      </span>
                    </td>
                    <td className="px-4 py-3.5">
                      <div className="flex flex-wrap gap-1">
                        {(k.allowedNamespaces || ["*"]).map((ns) => (
                          <span
                            key={ns}
                            className="rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                          >
                            {ns}
                          </span>
                        ))}
                      </div>
                    </td>
                    <td className="px-4 py-3.5 text-slate-500 tabular-nums">
                      {k.lastUsedAt ? new Date(k.lastUsedAt).toLocaleString() : "Never"}
                    </td>
                    <td className="px-4 py-3.5">
                      <span
                        className={`rounded-md px-2.5 py-0.5 text-[11px] font-semibold ${
                          k.isRevoked
                            ? "bg-rose-50 text-rose-700"
                            : "bg-emerald-50 text-emerald-700"
                        }`}
                      >
                        {k.isRevoked ? "Revoked" : "Active"}
                      </span>
                    </td>
                    <td className="px-4 py-3.5 text-right">
                      {k.isRevoked || !caps.canRevokeApiKey(k.role) ? (
                        <span className="text-slate-400">—</span>
                      ) : (
                        <button
                          onClick={() => setRevokeTarget(k)}
                          className="rounded-lg border border-slate-300 bg-white px-3 py-1 text-xs font-medium text-slate-700 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-700"
                        >
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Create API Key Modal (matching Polar Ref 5) */}
      <Modal
        open={modalOpen}
        title="Create API Key"
        subtitle="Generate a scoped Public or Private API credential."
        onClose={() => setModalOpen(false)}
        maxWidth="max-w-2xl"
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
              form="create-apikey-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Generating..." : "Generate Key"}
            </button>
          </>
        }
      >
        <form id="create-apikey-form" onSubmit={handleCreate} className="space-y-4">
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Key Label</span>
            <input
              placeholder="e.g. Web App (Prod) or CI Pipeline"
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>

          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Key Type</span>
            <div className={`grid grid-cols-1 gap-2.5 ${canAdmin ? "sm:grid-cols-2" : ""}`}>
              {[
                {
                  id: "public" as const,
                  title: "Public Key · pk_",
                  desc: "Use in client apps (browsers, mobile) to start sessions via /v1/public/*."
                },
                ...(canAdmin
                  ? [
                      {
                        id: "private" as const,
                        title: "Private Key · sk_",
                        desc: "Use on your server (backend jobs, CI/CD, pipecat-k8s CLI, or SDK)."
                      }
                    ]
                  : [])
              ].map((opt) => {
                const selected = keyType === opt.id;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    onClick={() => setKeyType(opt.id)}
                    className={`flex flex-col items-start rounded-xl border p-3.5 text-left transition ${
                      selected
                        ? "border-indigo-600 bg-indigo-50/40 ring-1 ring-indigo-600"
                        : "border-slate-200 bg-white hover:bg-slate-50"
                    }`}
                  >
                    <div className="flex items-center gap-2">
                      <span
                        className={`flex h-3.5 w-3.5 items-center justify-center rounded-full border ${
                          selected ? "border-indigo-600 bg-indigo-600" : "border-slate-300 bg-white"
                        }`}
                      >
                        {selected && <span className="h-1.5 w-1.5 rounded-full bg-white" />}
                      </span>
                      <span className="font-semibold text-slate-900">{opt.title}</span>
                    </div>
                    <span className="mt-1 text-[11px] leading-snug text-slate-500">{opt.desc}</span>
                  </button>
                );
              })}
            </div>
            {!canAdmin && (
              <p className="text-[11px] text-slate-500">
                Private (<code className="rounded bg-slate-100 px-1 py-0.5">sk_</code>) keys require
                Org Admin or System Admin role.
              </p>
            )}
          </div>

          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Role</span>
            <RoleSelectorCards value={role} onChange={setRole} maxRole={caps.role} />
          </div>

          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Allowed Organizations</span>
            <OrgChipsPicker
              selected={selectedOrgs}
              organizations={organizations}
              allowWildcard={isSystemAdmin}
              onChange={setSelectedOrgs}
            />
          </div>

          <label className="block max-w-xs text-xs">
            <span className="font-semibold text-slate-800">
              Expiration (days) <span className="font-normal text-slate-400">(optional)</span>
            </span>
            <input
              type="number"
              min={1}
              placeholder="e.g. 90"
              value={expiresInDays}
              onChange={(e) => setExpiresInDays(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        </form>
      </Modal>

      <ConfirmDialog
        open={Boolean(revokeTarget)}
        title={`Revoke API key '${revokeTarget?.name}'?`}
        description={`Any clients or CI pipelines authenticating with ${revokeTarget?.keyPrefix}•••• will immediately receive HTTP 401.`}
        confirmLabel="Revoke Key"
        busy={busy}
        onConfirm={confirmRevoke}
        onCancel={() => setRevokeTarget(null)}
      />
    </div>
  );
}
