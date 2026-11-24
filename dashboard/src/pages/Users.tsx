import React, { useCallback, useEffect, useState } from "react";
import { Pencil, ShieldCheck, Trash2, UserPlus } from "lucide-react";
import { api, getActiveNamespace, type UserRecord, type UserRole } from "../api/client";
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
  currentUserEmail?: string;
}

export function Users({ organizations, caps, currentUserEmail }: Props) {
  const { isSystemAdmin } = caps;
  const activeNs = getActiveNamespace();
  const [users, setUsers] = useState<UserRecord[]>([]);

  // Add Team Member Modal
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("operator");
  const [selectedOrgs, setSelectedOrgs] = useState<string[]>([]);

  // Edit User Organizations Modal (replaces browser prompt())
  const [editOrgsUser, setEditOrgsUser] = useState<UserRecord | null>(null);
  const [editOrgsList, setEditOrgsList] = useState<string[]>([]);

  const [deleteTarget, setDeleteTarget] = useState<UserRecord | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setUsers(await api.listUsers());
      setError(null);
    } catch (err) {
      setError(String(err));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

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
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleRoleChange(user: UserRecord, newRole: string) {
    try {
      await api.updateUser(user.id, { role: newRole });
      await load();
    } catch (err) {
      setError(String(err));
    }
  }

  function openEditOrgs(user: UserRecord) {
    setEditOrgsUser(user);
    setEditOrgsList(user.allowedNamespaces || ["*"]);
  }

  async function saveEditOrgs() {
    if (!editOrgsUser) return;
    setBusy(true);
    setError(null);
    try {
      await api.updateUser(editOrgsUser.id, { allowedNamespaces: editOrgsList });
      setEditOrgsUser(null);
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleActive(user: UserRecord) {
    try {
      await api.updateUser(user.id, { isActive: !user.isActive });
      await load();
    } catch (err) {
      setError(String(err));
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      await api.deleteUser(deleteTarget.id);
      setDeleteTarget(null);
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-slate-900">Users &amp; RBAC</h1>
          <p className="mt-0.5 text-xs text-slate-500">
            Manage local and OAuth2/OIDC SSO members with organization-scoped roles.
          </p>
        </div>
        <button
          onClick={openAddModal}
          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
        >
          <UserPlus className="h-4 w-4" /> Add Team Member
        </button>
      </div>

      {error && (
        <div className="rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          {error}
        </div>
      )}

      {/* Users Table */}
      <div className="overflow-hidden rounded-xl border border-slate-200 bg-white shadow-2xs">
        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-slate-200 bg-slate-50/80 text-[11px] font-semibold text-slate-500">
              <tr>
                <th className="px-4 py-3">User</th>
                <th className="px-4 py-3">Provider</th>
                <th className="px-4 py-3">Role</th>
                <th className="px-4 py-3">Organizations</th>
                <th className="px-4 py-3">Status</th>
                <th className="px-4 py-3">Last Login</th>
                <th className="px-4 py-3 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-200/80">
              {users.map((u) => {
                const isSelf =
                  Boolean(currentUserEmail) &&
                  u.email.toLowerCase() === currentUserEmail!.toLowerCase();
                const canManageRow = caps.canManageRole(u.role);
                return (
                  <tr key={u.id} className="transition hover:bg-slate-50/70">
                    <td className="px-4 py-3.5">
                      <div className="flex items-center gap-1.5 font-semibold text-slate-900">
                        <span>{u.name}</span>
                        {isSelf && (
                          <span className="rounded bg-indigo-50 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700">
                            You
                          </span>
                        )}
                      </div>
                      <div className="font-mono text-[11px] text-slate-500">{u.email}</div>
                    </td>
                    <td className="px-4 py-3.5">
                      <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-700 uppercase">
                        <ShieldCheck className="h-3 w-3 text-indigo-600" />
                        {u.authProvider}
                      </span>
                    </td>
                    <td className="px-4 py-3.5">
                      <select
                        value={u.role}
                        disabled={!canManageRow || isSelf}
                        onChange={(e) => handleRoleChange(u, e.target.value)}
                        className="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-800 focus:border-indigo-500 focus:outline-none disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500"
                      >
                        <option value="viewer">Viewer</option>
                        <option value="operator">Operator</option>
                        <option value="admin">Org Admin</option>
                        {isSystemAdmin && <option value="system_admin">System Admin</option>}
                      </select>
                    </td>
                    <td className="px-4 py-3.5">
                      <button
                        onClick={() => openEditOrgs(u)}
                        disabled={!canManageRow}
                        className="inline-flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-left transition hover:border-indigo-300 disabled:cursor-not-allowed disabled:opacity-60"
                        title="Edit allowed organizations"
                      >
                        {(u.allowedNamespaces || ["*"]).map((ns) => (
                          <span
                            key={ns}
                            className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700"
                          >
                            {ns}
                          </span>
                        ))}
                        {canManageRow && <Pencil className="ml-1 h-3 w-3 text-slate-400" />}
                      </button>
                    </td>
                    <td className="px-4 py-3.5">
                      <button
                        onClick={() => handleToggleActive(u)}
                        disabled={!canManageRow || isSelf}
                        className={`rounded-md px-2.5 py-0.5 text-[11px] font-semibold transition disabled:cursor-not-allowed disabled:opacity-60 ${
                          u.isActive
                            ? "bg-emerald-50 text-emerald-700 hover:bg-emerald-100"
                            : "bg-slate-100 text-slate-500 hover:bg-slate-200"
                        }`}
                      >
                        {u.isActive ? "Active" : "Disabled"}
                      </button>
                    </td>
                    <td className="px-4 py-3.5 text-slate-500 tabular-nums">
                      {u.lastLoginAt ? new Date(u.lastLoginAt).toLocaleString() : "Never"}
                    </td>
                    <td className="px-4 py-3.5 text-right">
                      {isSelf || !canManageRow ? (
                        <span className="text-[11px] text-slate-400">—</span>
                      ) : (
                        <button
                          onClick={() => setDeleteTarget(u)}
                          className="rounded-lg border border-slate-200 bg-white p-1.5 text-slate-400 hover:border-rose-300 hover:bg-rose-50 hover:text-rose-600"
                          title="Delete user"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* Add Team Member Modal (matching Polar Enterprise Design 2) */}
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
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Email address</span>
              <input
                type="email"
                placeholder="jordan@acme.com"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
              />
            </label>
            <label className="block text-xs">
              <span className="font-semibold text-slate-800">Full Name</span>
              <input
                placeholder="Jordan Taylor"
                value={name}
                onChange={(e) => setName(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
              />
            </label>
          </div>

          <label className="block text-xs">
            <span className="font-semibold text-slate-800">Initial Password (min 6 chars)</span>
            <input
              type="password"
              minLength={6}
              placeholder="••••••••"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-xs text-slate-900 focus:border-indigo-500 focus:outline-none"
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
              onClick={saveEditOrgs}
              disabled={busy || editOrgsList.length === 0}
              className="rounded-lg bg-indigo-600 px-4 py-2 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-50"
            >
              {busy ? "Saving..." : "Save Access"}
            </button>
          </>
        }
      >
        <OrgChipsPicker
          selected={editOrgsList}
          organizations={organizations}
          allowWildcard={isSystemAdmin}
          onChange={setEditOrgsList}
        />
      </Modal>

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title={`Delete user '${deleteTarget?.email}'?`}
        description="This permanently removes the user account and invalidates their dashboard session."
        confirmLabel="Delete User"
        busy={busy}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </div>
  );
}
