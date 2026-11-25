import React, { useState } from "react";
import {
  Check,
  Copy,
  KeyRound,
  Link2,
  Pencil,
  Plus,
  Search,
  Shield,
  ShieldCheck,
  Trash2,
  UserPlus,
  Users as UsersIcon
} from "lucide-react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  type AuthConfig,
  type ScimTokenCreated,
  type ScimTokenRecord,
  type UserRecord,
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
  currentUserEmail?: string;
}

function getInitials(name: string, email: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  if (parts.length >= 2) return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
  if (parts.length === 1 && parts[0].length >= 2) return parts[0].slice(0, 2).toUpperCase();
  return email.slice(0, 2).toUpperCase();
}

export function Users({ organizations, caps, currentUserEmail }: Props) {
  const toast = useToast();
  const { isSystemAdmin } = caps;
  const activeNs = getActiveNamespace();
  const [sectionTab, setSectionTab] = useState<"members" | "sso">("members");
  const [query, setQuery] = useState("");
  const [roleFilter, setRoleFilter] = useState<string>("all");

  // SAML / SCIM Provisioning state (system_admin)
  const [scimModalOpen, setScimModalOpen] = useState(false);
  const [scimTokenName, setScimTokenName] = useState("Okta SCIM Provisioner");
  const [scimExpiryDays, setScimExpiryDays] = useState("365");
  // Tenants the new SCIM token may provision into; ["*"] = cluster-wide.
  const [scimNamespaces, setScimNamespaces] = useState<string[]>([]);
  const [createdScimToken, setCreatedScimToken] = useState<ScimTokenCreated | null>(null);
  const [revokeScimTarget, setRevokeScimTarget] = useState<ScimTokenRecord | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Add Team Member Modal
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("operator");
  const [selectedOrgs, setSelectedOrgs] = useState<string[]>([]);

  // Edit User Profile / Reset Password Modal
  const [editUser, setEditUser] = useState<UserRecord | null>(null);
  const [editName, setEditName] = useState("");
  const [editPassword, setEditPassword] = useState("");

  // Edit User Organizations Modal
  const [editOrgsUser, setEditOrgsUser] = useState<UserRecord | null>(null);
  const [editOrgsList, setEditOrgsList] = useState<string[]>([]);

  // Confirmations
  const [toggleTarget, setToggleTarget] = useState<UserRecord | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<UserRecord | null>(null);
  const [busy, setBusy] = useState(false);

  const {
    data: { users, authCfg, scimTokens },
    loading,
    error,
    setError,
    reload: load
  } = useResource(
    async () => {
      const [userList, cfg, tokens] = await Promise.all([
        api.listUsers(),
        api.getAuthConfig().catch(() => null),
        isSystemAdmin ? api.listScimTokens().catch(() => [] as ScimTokenRecord[]) : Promise.resolve([])
      ]);
      return { users: userList, authCfg: cfg, scimTokens: tokens };
    },
    {
      users: [] as UserRecord[],
      authCfg: null as AuthConfig | null,
      scimTokens: [] as ScimTokenRecord[]
    },
    [isSystemAdmin]
  );

  async function copyValue(key: string, value: string) {
    try {
      if (!navigator.clipboard?.writeText) {
        throw new Error("Clipboard unavailable");
      }
      await navigator.clipboard.writeText(value);
      setCopiedKey(key);
      toast.success("Copied to clipboard");
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1800);
    } catch {
      toast.error("Copy failed", "Browser blocked clipboard access.");
    }
  }

  async function handleCreateScimToken(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const days = scimExpiryDays.trim() ? Number(scimExpiryDays) : null;
      if (scimNamespaces.length === 0) {
        throw new Error("Pick at least one organization this token may provision into.");
      }
      const created = await api.createScimToken({
        name: scimTokenName.trim(),
        expiresInDays: days && days > 0 ? days : null,
        allowedNamespaces: scimNamespaces
      });
      setScimModalOpen(false);
      setCreatedScimToken(created);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmRevokeScimToken() {
    if (!revokeScimTarget) return;
    setBusy(true);
    try {
      await api.revokeScimToken(revokeScimTarget.id);
      toast.success(`Revoked SCIM token '${revokeScimTarget.name}'`);
      setRevokeScimTarget(null);
      await load();
    } catch (err) {
      toast.error("Failed to revoke SCIM token", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  function openAddModal() {
    setError(null);
    setEmail("");
    setName("");
    setPassword("");
    setRole("operator");
    setSelectedOrgs(
      activeNs === "*"
        ? isSystemAdmin
          ? ["*"]
          : organizations[0]
            ? [organizations[0].namespace]
            : []
        : [activeNs]
    );
    setAddModalOpen(true);
  }

  function openEditUserModal(u: UserRecord) {
    setError(null);
    setEditUser(u);
    setEditName(u.name);
    setEditPassword("");
  }

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createUser({
        email: email.trim(),
        name: name.trim(),
        password,
        role,
        allowedNamespaces: selectedOrgs.length > 0 ? selectedOrgs : undefined
      });
      setAddModalOpen(false);
      toast.success(`Added team member '${name.trim()}'`);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleSaveEditUser(e: React.FormEvent) {
    e.preventDefault();
    if (!editUser) return;
    setBusy(true);
    setError(null);
    try {
      await api.updateUser(editUser.id, {
        name: editName.trim() || undefined,
        password:
          (editUser.authProvider ?? "local") === "local" ? editPassword || undefined : undefined
      });
      toast.success(
        `Updated '${editUser.email}'`,
        editPassword ? "Profile and password updated." : "Profile updated."
      );
      setEditUser(null);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleRoleChange(user: UserRecord, newRole: string) {
    try {
      await api.updateUser(user.id, { role: newRole });
      toast.success("Role updated", `${user.name} is now ${newRole.replace("_", " ")}.`);
      await load();
    } catch (err) {
      toast.error("Role update failed", formatApiError(err));
    }
  }

  function openEditOrgs(user: UserRecord) {
    setError(null);
    setEditOrgsUser(user);
    setEditOrgsList(user.allowedNamespaces || ["*"]);
  }

  async function saveEditOrgs() {
    if (!editOrgsUser) return;
    setBusy(true);
    setError(null);
    try {
      await api.updateUser(editOrgsUser.id, { allowedNamespaces: editOrgsList });
      toast.success("Organization access updated", editOrgsUser.email);
      setEditOrgsUser(null);
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmToggleActive() {
    if (!toggleTarget) return;
    setBusy(true);
    try {
      const nextState = !toggleTarget.isActive;
      await api.updateUser(toggleTarget.id, { isActive: nextState });
      toast.success(
        nextState ? `Enabled '${toggleTarget.name}'` : `Disabled '${toggleTarget.name}'`
      );
      setToggleTarget(null);
      await load();
    } catch (err) {
      toast.error("Status update failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteUser(deleteTarget.id);
      toast.success(`Deleted user '${deleteTarget.email}'`);
      setDeleteTarget(null);
      await load();
    } catch (err) {
      toast.error("Delete failed", formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const filteredUsers = users.filter((u) => {
    if (roleFilter !== "all" && u.role !== roleFilter) return false;
    const q = query.trim().toLowerCase();
    if (!q) return true;
    return (
      u.name.toLowerCase().includes(q) ||
      u.email.toLowerCase().includes(q) ||
      (u.allowedNamespaces || []).some((ns) => ns.toLowerCase().includes(q))
    );
  });

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0">
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Users &amp; RBAC</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Manage local, OAuth2/OIDC, SAML 2.0 SSO, and SCIM 2.0 provisioned members with
            organization-scoped roles.
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {isSystemAdmin && (
            <div className="inline-flex rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
              <button
                type="button"
                onClick={() => setSectionTab("members")}
                className={`inline-flex min-h-[28px] items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition ${
                  sectionTab === "members"
                    ? "bg-indigo-600 text-white"
                    : "text-slate-600 hover:bg-slate-100"
                }`}
              >
                <UsersIcon className="h-3.5 w-3.5" /> Members
              </button>
              <button
                type="button"
                onClick={() => setSectionTab("sso")}
                className={`inline-flex min-h-[28px] items-center gap-1.5 rounded-md px-2.5 py-1 font-medium transition ${
                  sectionTab === "sso"
                    ? "bg-indigo-600 text-white"
                    : "text-slate-600 hover:bg-slate-100"
                }`}
              >
                <Link2 className="h-3.5 w-3.5" /> SSO &amp; SCIM
              </button>
            </div>
          )}
          {sectionTab === "members" ? (
            <button
              type="button"
              onClick={openAddModal}
              className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
            >
              <UserPlus className="h-4 w-4" /> Add Team Member
            </button>
          ) : (
            <button
              type="button"
              onClick={() => {
                setError(null);
                setScimTokenName("Okta SCIM Provisioner");
                setScimExpiryDays("365");
                setScimNamespaces(
                  organizations.some((o) => o.namespace === activeNs) ? [activeNs] : []
                );
                setScimModalOpen(true);
              }}
              className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
            >
              <Plus className="h-4 w-4" /> Generate SCIM Token
            </button>
          )}
        </div>
      </div>

      {error && !addModalOpen && !editUser && !editOrgsUser && !scimModalOpen && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {sectionTab === "sso" && isSystemAdmin ? (
        <div className="space-y-5">
          {/* SAML 2.0 Service Provider Card */}
          <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-slate-900">
                    SAML 2.0 Enterprise Single Sign-On
                  </h2>
                  <StatusBadge status={authCfg?.samlEnabled ? "Active" : "Disabled"} />
                </div>
                <p className="mt-1 text-xs text-slate-500">
                  Connect Okta, Microsoft Entra ID, Google Workspace, or Ping Identity using signed
                  SAML 2.0 assertions with XMLDSig verification and group-to-role mapping.
                </p>
              </div>
              {authCfg?.samlMetadataUrl && (
                <a
                  href="/auth/saml/metadata"
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex min-h-[30px] items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                >
                  Download SP Metadata XML
                </a>
              )}
            </div>

            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {[
                {
                  key: "entity",
                  label: "SP Entity ID / Metadata URL",
                  value: authCfg?.samlMetadataUrl || `${window.location.origin}/auth/saml/metadata`
                },
                {
                  key: "acs",
                  label: "ACS Callback URL (HTTP-POST Binding)",
                  value: authCfg?.samlAcsUrl || `${window.location.origin}/auth/saml/acs`
                }
              ].map((item) => (
                <div
                  key={item.key}
                  className="rounded-lg border border-slate-200 bg-slate-50/70 p-3"
                >
                  <div className="text-[11px] font-semibold text-slate-600">{item.label}</div>
                  <div className="mt-1.5 flex items-center justify-between gap-2">
                    <code className="truncate font-mono text-[11px] text-slate-800">
                      {item.value}
                    </code>
                    <button
                      type="button"
                      onClick={() => copyValue(item.key, item.value)}
                      className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-slate-200 bg-white text-slate-500 hover:border-indigo-300 hover:text-indigo-600"
                      aria-label={`Copy ${item.label}`}
                    >
                      {copiedKey === item.key ? (
                        <Check className="h-3.5 w-3.5 text-emerald-600" />
                      ) : (
                        <Copy className="h-3.5 w-3.5" />
                      )}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </section>

          {/* SCIM 2.0 Automated Provisioning Card */}
          <section className="rounded-xl border border-slate-200 bg-white p-5 shadow-2xs space-y-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-slate-900">
                    SCIM 2.0 Directory Provisioning
                  </h2>
                  <StatusBadge status={authCfg?.scimEnabled !== false ? "Active" : "Disabled"} />
                </div>
                <p className="mt-1 text-xs text-slate-500">
                  Automate user onboarding, role sync, and instant offboarding (
                  <code className="rounded bg-slate-100 px-1">active=false</code>) directly from
                  your IdP using RFC 7643/7644 endpoints.
                </p>
              </div>
            </div>

            <div className="rounded-lg border border-slate-200 bg-slate-50/70 p-3">
              <div className="text-[11px] font-semibold text-slate-600">
                SCIM 2.0 Connector Base URL
              </div>
              <div className="mt-1.5 flex items-center justify-between gap-2">
                <code className="truncate font-mono text-[11px] text-slate-800">
                  {authCfg?.scimBaseUrl || `${window.location.origin}/scim/v2`}
                </code>
                <button
                  type="button"
                  onClick={() =>
                    copyValue("scim", authCfg?.scimBaseUrl || `${window.location.origin}/scim/v2`)
                  }
                  className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md border border-slate-200 bg-white text-slate-500 hover:border-indigo-300 hover:text-indigo-600"
                  aria-label="Copy SCIM Base URL"
                >
                  {copiedKey === "scim" ? (
                    <Check className="h-3.5 w-3.5 text-emerald-600" />
                  ) : (
                    <Copy className="h-3.5 w-3.5" />
                  )}
                </button>
              </div>
            </div>

            {scimTokens.length === 0 ? (
              <EmptyState
                icon={KeyRound}
                title="No SCIM bearer tokens yet"
                description="Generate a bearer token and paste it into Okta or Microsoft Entra ID SCIM provisioning settings."
              />
            ) : (
              <div className="overflow-hidden rounded-xl border border-slate-200">
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                      <tr>
                        <th className="whitespace-nowrap px-4 py-2.5">Token Name</th>
                        <th className="whitespace-nowrap px-4 py-2.5">Prefix</th>
                        <th className="whitespace-nowrap px-4 py-2.5">Scope</th>
                        <th className="whitespace-nowrap px-4 py-2.5">Status</th>
                        <th className="whitespace-nowrap px-4 py-2.5">Last Used</th>
                        <th className="whitespace-nowrap px-4 py-2.5">Expires</th>
                        <th className="whitespace-nowrap px-4 py-2.5 text-right">Actions</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-200/80">
                      {scimTokens.map((tok) => (
                        <tr key={tok.id} className="hover:bg-slate-50/70">
                          <td className="whitespace-nowrap px-4 py-3 font-medium text-slate-900">
                            {tok.name}
                          </td>
                          <td className="whitespace-nowrap px-4 py-3 font-mono text-[11px] text-slate-600">
                            {tok.tokenPrefix}
                          </td>
                          <td className="px-4 py-3 font-mono text-[11px] text-slate-600">
                            {(tok.allowedNamespaces ?? ["*"]).includes("*")
                              ? "* (all organizations)"
                              : (tok.allowedNamespaces ?? []).join(", ")}
                          </td>
                          <td className="whitespace-nowrap px-4 py-3">
                            <StatusBadge status={tok.isRevoked ? "Revoked" : "Active"} />
                          </td>
                          <td className="whitespace-nowrap px-4 py-3 text-slate-500 tabular-nums">
                            {tok.lastUsedAt ? formatShortDateTime(tok.lastUsedAt) : "Never"}
                          </td>
                          <td className="whitespace-nowrap px-4 py-3 text-slate-500 tabular-nums">
                            {tok.expiresAt ? formatShortDateTime(tok.expiresAt) : "Never"}
                          </td>
                          <td className="whitespace-nowrap px-4 py-3 text-right">
                            {tok.isRevoked ? (
                              <span className="text-[11px] text-slate-400">Revoked</span>
                            ) : (
                              <button
                                type="button"
                                onClick={() => setRevokeScimTarget(tok)}
                                className="inline-flex h-7 items-center gap-1 rounded-lg border border-rose-200 bg-white px-2 text-xs font-medium text-rose-700 hover:bg-rose-50"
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
          </section>
        </div>
      ) : (
      <>
      {/* Search & Role Filter */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative w-full max-w-sm">
          <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Search team members"
            placeholder="Search by name, email, or organization..."
            className="w-full rounded-lg border border-slate-200 bg-white py-2 pr-3 pl-9 text-xs text-slate-900 shadow-2xs placeholder:text-slate-400"
          />
        </div>
        <div className="inline-flex flex-wrap rounded-lg border border-slate-200 bg-white p-1 text-xs shadow-2xs">
          {[
            { id: "all", label: "All" },
            { id: "system_admin", label: "System Admin" },
            { id: "admin", label: "Org Admin" },
            { id: "operator", label: "Operator" },
            { id: "viewer", label: "Viewer" }
          ].map((r) => (
            <button
              key={r.id}
              type="button"
              onClick={() => setRoleFilter(r.id)}
              aria-pressed={roleFilter === r.id}
              className={`whitespace-nowrap rounded-md px-2.5 py-1 font-medium transition ${
                roleFilter === r.id
                  ? "bg-indigo-600 text-white"
                  : "text-slate-600 hover:bg-slate-100"
              }`}
            >
              {r.label}
            </button>
          ))}
        </div>
      </div>

      {/* Users Table */}
      {loading ? (
        <TableSkeleton rows={4} cols={7} />
      ) : filteredUsers.length === 0 ? (
        <EmptyState
          icon={Shield}
          title="No team members match this filter"
          description="Try clearing your search query or add a new team member."
        />
      ) : (
        <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
                <tr>
                  <th className="whitespace-nowrap px-4 py-3">User</th>
                  <th className="whitespace-nowrap px-4 py-3">Provider</th>
                  <th className="whitespace-nowrap px-4 py-3">Role</th>
                  <th className="whitespace-nowrap px-4 py-3">Organizations</th>
                  <th className="whitespace-nowrap px-4 py-3">Status</th>
                  <th className="whitespace-nowrap px-4 py-3">Last Login</th>
                  <th className="whitespace-nowrap px-4 py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/80">
                {filteredUsers.map((u) => {
                  const isSelf =
                    Boolean(currentUserEmail) &&
                    u.email.toLowerCase() === currentUserEmail!.toLowerCase();
                  const canManageRow = caps.canManageRole(u.role);
                  return (
                    <tr key={u.id} className="transition hover:bg-slate-50/70">
                      <td className="whitespace-nowrap px-4 py-3.5">
                        <div className="flex items-center gap-2.5">
                          <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-indigo-50 text-[11px] font-bold text-indigo-700 ring-1 ring-inset ring-indigo-200/70">
                            {getInitials(u.name, u.email)}
                          </span>
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5 font-semibold text-slate-900">
                              <span>{u.name}</span>
                              {isSelf && (
                                <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                                  You
                                </span>
                              )}
                            </div>
                            <div className="font-mono text-[11px] text-slate-500">{u.email}</div>
                          </div>
                        </div>
                      </td>
                      <td className="whitespace-nowrap px-4 py-3.5">
                        <span
                          className={`inline-flex items-center gap-1 whitespace-nowrap rounded-md px-2 py-0.5 text-[11px] font-medium uppercase ${
                            u.authProvider === "saml"
                              ? "bg-violet-50 text-violet-700"
                              : u.authProvider === "scim"
                                ? "bg-teal-50 text-teal-700"
                                : "bg-slate-100 text-slate-700"
                          }`}
                        >
                          <ShieldCheck className="h-3 w-3" />
                          {u.authProvider}
                        </span>
                      </td>
                      <td className="whitespace-nowrap px-4 py-3.5">
                        <select
                          value={u.role}
                          disabled={!canManageRow || isSelf}
                          aria-label={`Role for ${u.name}`}
                          onChange={(e) => void handleRoleChange(u, e.target.value)}
                          className="rounded-lg border border-slate-200 bg-white py-1 pl-2.5 text-xs font-medium text-slate-800 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500"
                        >
                          <option value="viewer">Viewer</option>
                          <option value="operator">Operator</option>
                          <option value="admin">Org Admin</option>
                          {isSystemAdmin && <option value="system_admin">System Admin</option>}
                        </select>
                      </td>
                      <td className="px-4 py-3.5">
                        <button
                          type="button"
                          onClick={() => openEditOrgs(u)}
                          disabled={!canManageRow}
                          className="inline-flex min-h-[28px] flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-left transition hover:border-indigo-300 disabled:cursor-not-allowed disabled:opacity-60"
                          title="Edit allowed organizations"
                        >
                          {(u.allowedNamespaces || ["*"]).map((ns) => (
                            <span
                              key={ns}
                              className="whitespace-nowrap rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700"
                            >
                              {ns}
                            </span>
                          ))}
                          {canManageRow && <Pencil className="ml-1 h-3 w-3 text-slate-400" />}
                        </button>
                      </td>
                      <td className="whitespace-nowrap px-4 py-3.5">
                        <StatusBadge status={u.isActive ? "Active" : "Disabled"} />
                      </td>
                      <td
                        title={u.lastLoginAt ? new Date(u.lastLoginAt).toLocaleString() : undefined}
                        className="whitespace-nowrap px-4 py-3.5 text-slate-500 tabular-nums"
                      >
                        {u.lastLoginAt ? formatShortDateTime(u.lastLoginAt) : "Never"}
                      </td>
                      <td className="whitespace-nowrap px-4 py-3.5 text-right">
                        {isSelf || !canManageRow ? (
                          <span className="text-[11px] text-slate-400">—</span>
                        ) : (
                          <div className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => setToggleTarget(u)}
                              className="h-7 rounded-lg border border-slate-200 bg-white px-2 text-xs font-medium text-slate-700 hover:border-indigo-300 hover:text-indigo-700"
                            >
                              {u.isActive ? "Disable" : "Enable"}
                            </button>
                            <button
                              type="button"
                              onClick={() => openEditUserModal(u)}
                              aria-label={`Edit or reset password for ${u.name}`}
                              className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-500 hover:border-indigo-300 hover:text-indigo-600"
                              title="Edit profile / reset password"
                            >
                              <KeyRound className="h-3.5 w-3.5" />
                            </button>
                            <button
                              type="button"
                              onClick={() => setDeleteTarget(u)}
                              aria-label={`Delete user ${u.email}`}
                              className="flex h-7 w-7 items-center justify-center rounded-lg border border-slate-200 bg-white text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                              title="Delete user"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
      </>
      )}

      {/* Add Team Member Modal */}
      <Modal
        open={addModalOpen}
        title="Add Team Member"
        subtitle="Create a local user account with role-based and organization-scoped permissions."
        onClose={() => setAddModalOpen(false)}
        maxWidth="max-w-xl"
        footer={
          <>
            <button
              type="button"
              onClick={() => setAddModalOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="add-user-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white shadow-2xs hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Creating..." : "Create Member"}
            </button>
          </>
        }
      >
        <form id="add-user-form" onSubmit={handleCreate} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Email address</span>
              <input
                type="email"
                placeholder="jordan@acme.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
              />
            </label>
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Full Name</span>
              <input
                placeholder="Jordan Taylor"
                value={name}
                onChange={(e) => setName(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
              />
            </label>
          </div>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Initial Password (min 12 chars)</span>
            <input
              type="password"
              minLength={12}
              placeholder="••••••••••••"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>

          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Role</span>
            <RoleSelectorCards value={role} onChange={setRole} maxRole={caps.role} />
          </div>

          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Organizations</span>
            <OrgChipsPicker
              selected={selectedOrgs}
              organizations={organizations}
              allowWildcard={isSystemAdmin}
              onChange={setSelectedOrgs}
            />
          </div>
        </form>
      </Modal>

      {/* Edit User / Reset Password Modal */}
      <Modal
        open={Boolean(editUser)}
        title="Edit Member / Reset Password"
        subtitle={editUser ? editUser.email : undefined}
        onClose={() => setEditUser(null)}
        maxWidth="max-w-md"
        footer={
          <>
            <button
              type="button"
              onClick={() => setEditUser(null)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="edit-user-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Changes"}
            </button>
          </>
        }
      >
        <form id="edit-user-form" onSubmit={handleSaveEditUser} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Full Name</span>
            <input
              value={editName}
              onChange={(e) => setEditName(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          {editUser && (editUser.authProvider ?? "local") === "local" ? (
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">
              New Password{" "}
              <span className="font-normal text-slate-400">(min 12 chars, leave blank to keep)</span>
            </span>
            <input
              type="password"
              minLength={12}
              placeholder="••••••••••••"
              value={editPassword}
              onChange={(e) => setEditPassword(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          ) : (
            <p className="text-xs text-slate-500">
              This account signs in through SSO ({editUser?.authProvider}). Its password is managed
              by the identity provider.
            </p>
          )}
        </form>
      </Modal>

      {/* Edit User Organizations Modal */}
      <Modal
        open={Boolean(editOrgsUser)}
        title="Edit Allowed Organizations"
        subtitle={editOrgsUser ? `${editOrgsUser.name} (${editOrgsUser.email})` : undefined}
        onClose={() => setEditOrgsUser(null)}
        maxWidth="max-w-md"
        footer={
          <>
            <button
              type="button"
              onClick={() => setEditOrgsUser(null)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={() => void saveEditOrgs()}
              disabled={busy || editOrgsList.length === 0}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Access"}
            </button>
          </>
        }
      >
        <div className="space-y-3">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <OrgChipsPicker
            selected={editOrgsList}
            organizations={organizations}
            allowWildcard={isSystemAdmin}
            onChange={setEditOrgsList}
          />
        </div>
      </Modal>

      {/* Confirm Enable / Disable */}
      <ConfirmDialog
        open={Boolean(toggleTarget)}
        title={`${toggleTarget?.isActive ? "Disable" : "Enable"} user '${toggleTarget?.name}'?`}
        description={
          toggleTarget?.isActive
            ? `Disabling ${toggleTarget.email} will immediately block dashboard sign-ins and invalidate active sessions.`
            : `Re-enabling ${toggleTarget?.email} will restore their dashboard access.`
        }
        confirmLabel={toggleTarget?.isActive ? "Disable User" : "Enable User"}
        tone={toggleTarget?.isActive ? "danger" : "primary"}
        busy={busy}
        onConfirm={() => void confirmToggleActive()}
        onCancel={() => setToggleTarget(null)}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete user '${deleteTarget?.email}'?`}
        description="This permanently removes the user account and invalidates their dashboard session."
        confirmLabel="Delete User"
        busy={busy}
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeleteTarget(null)}
      />

      {/* Generate SCIM Bearer Token Modal */}
      <Modal
        open={scimModalOpen}
        title="Generate SCIM 2.0 Bearer Token"
        subtitle="Creates a hashed bearer token for automated IdP user provisioning via /scim/v2."
        onClose={() => setScimModalOpen(false)}
        maxWidth="max-w-md"
        footer={
          <>
            <button
              type="button"
              onClick={() => setScimModalOpen(false)}
              className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-medium text-slate-700 hover:bg-slate-50"
            >
              Cancel
            </button>
            <button
              type="submit"
              form="create-scim-token-form"
              disabled={busy}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Generating..." : "Generate Token"}
            </button>
          </>
        }
      >
        <form id="create-scim-token-form" onSubmit={handleCreateScimToken} className="space-y-4">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
              {error}
            </div>
          )}
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Token Name</span>
            <input
              value={scimTokenName}
              onChange={(e) => setScimTokenName(e.target.value)}
              placeholder="e.g. Okta Production SCIM"
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900"
            />
          </label>
          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Expiry (days, blank = never)</span>
            <input
              type="number"
              min={1}
              max={3650}
              value={scimExpiryDays}
              onChange={(e) => setScimExpiryDays(e.target.value)}
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 font-mono text-xs text-slate-900"
            />
          </label>
          <div className="space-y-1.5 text-xs">
            <span className="block font-semibold text-slate-800">Provisioning scope</span>
            <OrgChipsPicker
              selected={scimNamespaces}
              organizations={organizations}
              allowWildcard
              onChange={setScimNamespaces}
            />
            <p className="text-[11px] text-slate-500">
              The IdP can only see, create and grant access to users in these organizations.
              Choose <span className="font-mono">*</span> only for an IdP that provisions every
              tenant; give each tenant&apos;s IdP its own token otherwise.
            </p>
          </div>
        </form>
      </Modal>

      <OneTimeSecretModal
        open={Boolean(createdScimToken)}
        title="SCIM Bearer Token Created"
        subtitle={
          createdScimToken
            ? `Token '${createdScimToken.name}' — copy into your IdP SCIM connector now. It is hashed at rest and will not be shown again.`
            : ""
        }
        secretLabel="SCIM 2.0 Bearer Token"
        secretValue={createdScimToken?.token || ""}
        onClose={() => setCreatedScimToken(null)}
      />

      <ConfirmDialog
        open={Boolean(revokeScimTarget)}
        title={`Revoke SCIM token '${revokeScimTarget?.name}'?`}
        description="IdP provisioning requests using this token will immediately fail with HTTP 401."
        confirmLabel="Revoke Token"
        busy={busy}
        onConfirm={() => void confirmRevokeScimToken()}
        onCancel={() => setRevokeScimTarget(null)}
      />
    </div>
  );
}
