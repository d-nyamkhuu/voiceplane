import React, { useState } from "react";
import { Key, Plus, Search } from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type ApiKeyCreated,
  type ApiKeyRecord,
  type UserRole
} from "../api/client";
import type { RoleCapabilities } from "../auth/permissions";
import { StatusBadge } from "../components/Badges";
import { useToast } from "../components/Toast";
import {
  ConfirmDialog,
  EmptyState,
  Modal,
  OneTimeSecretModal,
  OrgChipsPicker,
  RoleSelectorCards,
  TableSkeleton,
  formatShortDateTime,
  type OrgOption
} from "../components/ui";
import { useResource } from "../hooks/useResource";

interface Props {
  organizations: OrgOption[];
  caps: RoleCapabilities;
  gatewayPublicUrl?: string | null;
}

function renderExpiration(iso?: string | null) {
  if (!iso) return <span className="text-slate-400">Never</span>;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return <span className="text-slate-500">{iso}</span>;
  const diffDays = Math.ceil((d.getTime() - Date.now()) / (1000 * 60 * 60 * 24));
  if (diffDays <= 0) {
    return (
      <span className="whitespace-nowrap rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700">
        Expired
      </span>
    );
  }
  if (diffDays <= 7) {
    return (
      <span
        title={d.toLocaleString()}
        className="whitespace-nowrap rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-800"
      >
        In {diffDays}d
      </span>
    );
  }
  return (
    <span title={d.toLocaleString()} className="whitespace-nowrap text-slate-600 tabular-nums">
      {d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}
    </span>
  );
}

export function ApiKeys({ organizations, caps, gatewayPublicUrl }: Props) {
  const toast = useToast();
  const { isSystemAdmin, canAdmin, canOperate } = caps;
  const activeNs = getActiveNamespace();
  const initialSelectedNs =
    activeNs === "*"
      ? isSystemAdmin
        ? ["*"]
        : organizations[0]
          ? [organizations[0].namespace]
          : []
      : [activeNs];

  const {
    data: keys,
    loading,
    error,
    setError,
    reload: load
  } = useResource(() => api.listApiKeys(), [] as ApiKeyRecord[]);
  const [query, setQuery] = useState("");
  const [showRevoked, setShowRevoked] = useState(true);

  const [modalOpen, setModalOpen] = useState(false);
  const [name, setName] = useState("");
  const [keyType, setKeyType] = useState<"public" | "private">("public");
  const [role, setRole] = useState<UserRole>("operator");
  const [selectedOrgs, setSelectedOrgs] = useState<string[]>(initialSelectedNs);
  const [expiresInDays, setExpiresInDays] = useState("");
  const [createdKey, setCreatedKey] = useState<ApiKeyCreated | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<ApiKeyRecord | null>(null);
  const [busy, setBusy] = useState(false);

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
      setModalOpen(false);
      toast.success(`Generated API key '${created.name}'`);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmRevoke() {
    if (!revokeTarget) return;
    setBusy(true);
    try {
      await api.revokeApiKey(revokeTarget.id);
      toast.success(`Revoked API key '${revokeTarget.name}'`);
      setRevokeTarget(null);
      await load();
    } catch (err) {
      toast.error("Failed to revoke key", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const filteredKeys = keys.filter((k) => {
    if (!showRevoked && k.isRevoked) return false;
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      k.name.toLowerCase().includes(q) ||
      k.keyPrefix.toLowerCase().includes(q) ||
      (k.allowedNamespaces || []).some((ns) => ns.toLowerCase().includes(q))
    );
  });

  const revokedCount = keys.filter((k) => k.isRevoked).length;
  const origin =
    (gatewayPublicUrl || "").replace(/\/+$/, "") ||
    (typeof window !== "undefined" ? window.location.origin : "https://voice.example.com");

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="max-w-2xl min-w-0">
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
            type="button"
            onClick={openCreateModal}
            className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
          >
            <Plus className="h-4 w-4" /> Create API Key
          </button>
        )}
      </div>

      {error && !modalOpen && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {/* Search & Revoked Filter */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative w-full max-w-sm">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Search key name, prefix, or namespace..."
            className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
          />
        </div>
        {revokedCount > 0 && (
          <label className="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 shadow-2xs">
            <input
              type="checkbox"
              checked={showRevoked}
              onChange={(e) => setShowRevoked(e.target.checked)}
              className="rounded border-slate-300 accent-indigo-600"
            />
            Show revoked ({revokedCount})
          </label>
        )}
      </div>

      {/* API Keys Table */}
      {loading ? (
        <TableSkeleton rows={3} cols={9} />
      ) : filteredKeys.length === 0 ? (
        <EmptyState
          icon={Key}
          title={keys.length === 0 ? "No API keys created yet" : "No keys match your filter"}
          description={
            keys.length === 0
              ? "Generate a scoped Public (pk_) or Private (sk_) credential to authenticate apps and CI pipelines."
              : "Adjust your search filter or toggle 'Show revoked'."
          }
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="whitespace-nowrap px-3 py-3">Name</th>
                  <th className="whitespace-nowrap px-3 py-3">Key Prefix</th>
                  <th className="whitespace-nowrap px-3 py-3">Type</th>
                  <th className="whitespace-nowrap px-3 py-3">Role</th>
                  <th className="whitespace-nowrap px-3 py-3">Namespaces</th>
                  <th className="whitespace-nowrap px-3 py-3">Last Used</th>
                  <th className="whitespace-nowrap px-3 py-3">Expires</th>
                  <th className="whitespace-nowrap px-3 py-3">Status</th>
                  <th className="whitespace-nowrap px-3 py-3 text-right">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {filteredKeys.map((k) => (
                  <tr key={k.id} className="transition hover:bg-slate-50/70">
                    <td className="whitespace-nowrap px-3 py-3.5 font-semibold text-slate-900">
                      {k.name}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      <span className="whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700">
                        {k.keyPrefix}••••
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      <span className="whitespace-nowrap rounded-md bg-indigo-50 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 uppercase">
                        {k.keyType}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      <span className="whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700">
                        {k.role === "system_admin"
                          ? "System Admin"
                          : k.role === "admin"
                            ? "Org Admin"
                            : k.role}
                      </span>
                    </td>
                    <td className="px-3 py-3.5">
                      <div className="flex flex-wrap gap-1">
                        {(k.allowedNamespaces || ["*"]).map((ns) => (
                          <span
                            key={ns}
                            className="whitespace-nowrap rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                          >
                            {ns}
                          </span>
                        ))}
                      </div>
                    </td>
                    <td
                      title={k.lastUsedAt ? new Date(k.lastUsedAt).toLocaleString() : undefined}
                      className="whitespace-nowrap px-3 py-3.5 text-slate-500 tabular-nums"
                    >
                      {k.lastUsedAt ? formatShortDateTime(k.lastUsedAt) : "Never"}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      {renderExpiration(k.expiresAt)}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      <StatusBadge status={k.isRevoked ? "Revoked" : "Active"} />
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5 text-right">
                      {k.isRevoked || !caps.canRevokeApiKey(k.role, k.keyType) ? (
                        <span className="text-slate-400">—</span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => setRevokeTarget(k)}
                          className="h-7 rounded-lg border border-slate-300 bg-white px-2.5 text-xs font-medium text-slate-700 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-700"
                        >
                          Revoke
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* One-Time Key Reveal Modal with Quick-Start Snippets */}
      <OneTimeSecretModal
        open={Boolean(createdKey)}
        title={`API Key '${createdKey?.name || ""}' Ready`}
        subtitle="Store this credential securely and test with the quick-start snippet below."
        secretLabel={`${createdKey?.keyType === "private" ? "Private" : "Public"} API Key`}
        secretValue={createdKey?.key || ""}
        snippets={
          createdKey
            ? (() => {
                const concreteNs =
                  createdKey.allowedNamespaces?.find((ns) => ns && ns !== "*") ||
                  (activeNs && activeNs !== "*" ? activeNs : null);
                const nsQuery = concreteNs ? `?namespace=${encodeURIComponent(concreteNs)}` : "";
                return [
                  {
                    label: "cURL",
                    code:
                      createdKey.keyType === "public"
                        ? `curl -X POST "${origin}/v1/public/<agent-name>/start${nsQuery}" \\\n  -H "Authorization: Bearer ${createdKey.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"transport": "livekit", "createLiveKitRoom": true}'`
                        : `curl "${origin}/v1/agents${nsQuery}" \\\n  -H "Authorization: Bearer ${createdKey.key}"`
                  },
                  {
                    label: "CLI / Env",
                    code:
                      createdKey.keyType === "public"
                        ? `export VOICEPLANE_URL="${origin}"\nexport VOICEPLANE_PUBLIC_API_KEY="${createdKey.key}"\nvoiceplane agent start <agent-name>`
                        : `export VOICEPLANE_URL="${origin}"\nexport VOICEPLANE_PRIVATE_API_KEY="${createdKey.key}"\nvoiceplane agent list`
                  }
                ];
              })()
            : undefined
        }
        onClose={() => setCreatedKey(null)}
      />

      {/* Create API Key Modal */}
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
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Key Label</span>
            <input
              placeholder="e.g. Web App (Prod) or CI Pipeline"
              value={name}
              onChange={(e) => setName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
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
                        desc: "Use on your server (backend jobs, CI/CD, voiceplane CLI, or SDK)."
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
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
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
        onConfirm={() => void confirmRevoke()}
        onCancel={() => setRevokeTarget(null)}
      />
    </div>
  );
}
