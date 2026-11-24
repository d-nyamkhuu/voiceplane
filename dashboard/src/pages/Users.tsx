import React, { useCallback, useEffect, useState } from "react";
import { ShieldCheck, Trash2, UserPlus } from "lucide-react";
import { api, type UserRecord, type UserRole } from "../api/client";

export function Users() {
  const [users, setUsers] = useState<UserRecord[]>([]);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [role, setRole] = useState<UserRole>("operator");
  const [namespacesInput, setNamespacesInput] = useState("*");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  function parseNamespaces(raw: string): string[] {
    const items = raw
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    return items.length > 0 ? items : ["*"];
  }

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
        allowedNamespaces: parseNamespaces(namespacesInput)
      });
      setEmail("");
      setName("");
      setPassword("");
      setNamespacesInput("*");
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleRoleChange(user: UserRecord, newRole: string) {
    await api.updateUser(user.id, { role: newRole });
    await load();
  }

  async function handleNamespacesEdit(user: UserRecord) {
    const current = (user.allowedNamespaces || ["*"]).join(", ");
    const next = prompt(
      `Allowed namespaces for '${user.email}' (comma-separated, or * for all):`,
      current
    );
    if (next === null) return;
    await api.updateUser(user.id, { allowedNamespaces: parseNamespaces(next) });
    await load();
  }

  async function handleToggleActive(user: UserRecord) {
    await api.updateUser(user.id, { isActive: !user.isActive });
    await load();
  }

  async function handleDelete(user: UserRecord) {
    if (!confirm(`Delete user '${user.email}'?`)) return;
    try {
      await api.deleteUser(user.id);
      await load();
    } catch (err) {
      setError(String(err));
    }
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-lg font-semibold text-white">Users &amp; RBAC</h1>
        <p className="text-xs text-slate-400">
          Manage local and OAuth2/OIDC SSO users. Roles: <strong>admin</strong> (full access),{" "}
          <strong>operator</strong> (deploy/scale/secrets/keys), <strong>viewer</strong> (read-only).
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
          {error}
        </div>
      )}

      <form
        onSubmit={handleCreate}
        className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5"
      >
        <div className="flex items-center gap-2 text-sm font-semibold text-white">
          <UserPlus className="h-4 w-4 text-sky-400" /> Add Local User
        </div>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
          <input
            type="email"
            placeholder="user@company.com"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            required
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <input
            placeholder="Full Name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <input
            type="password"
            placeholder="Initial Password (min 6 chars)"
            minLength={6}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <select
            value={role}
            onChange={(e) => setRole(e.target.value as typeof role)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          >
            <option value="viewer">Viewer (Read-Only)</option>
            <option value="operator">Operator (Deploy &amp; Secrets)</option>
            <option value="admin">Org Admin (Scoped Admin)</option>
            <option value="system_admin">System Admin (Cluster-wide)</option>
          </select>
          <input
            placeholder="Allowed namespaces (* or ns1,ns2)"
            value={namespacesInput}
            onChange={(e) => setNamespacesInput(e.target.value)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
            title="Comma-separated Kubernetes namespaces or * for all"
          />
        </div>
        <button
          type="submit"
          disabled={busy}
          className="rounded-lg bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
        >
          {busy ? "Creating..." : "Create User"}
        </button>
      </form>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 bg-slate-950/60 text-slate-400">
            <tr>
              <th className="px-4 py-3 font-medium">User</th>
              <th className="px-4 py-3 font-medium">Provider</th>
              <th className="px-4 py-3 font-medium">Role</th>
              <th className="px-4 py-3 font-medium">Namespaces</th>
              <th className="px-4 py-3 font-medium">Status</th>
              <th className="px-4 py-3 font-medium">Last Login</th>
              <th className="px-4 py-3 text-right font-medium">Actions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {users.map((u) => (
              <tr key={u.id} className="hover:bg-slate-800/30">
                <td className="px-4 py-3">
                  <div className="font-medium text-white">{u.name}</div>
                  <div className="font-mono text-[11px] text-slate-400">{u.email}</div>
                </td>
                <td className="px-4 py-3">
                  <span className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-0.5 text-[11px] uppercase text-slate-300">
                    <ShieldCheck className="h-3 w-3 text-indigo-400" />
                    {u.authProvider}
                  </span>
                </td>
                <td className="px-4 py-3">
                  <select
                    value={u.role}
                    onChange={(e) => handleRoleChange(u, e.target.value)}
                    className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-xs text-slate-200"
                  >
                    <option value="viewer">viewer</option>
                    <option value="operator">operator</option>
                    <option value="admin">admin (org)</option>
                    <option value="system_admin">system_admin</option>
                  </select>
                </td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => handleNamespacesEdit(u)}
                    className="rounded border border-slate-700 bg-slate-950 px-2 py-1 font-mono text-[11px] text-indigo-300 hover:border-indigo-500"
                    title="Click to edit allowed namespaces"
                  >
                    {(u.allowedNamespaces || ["*"]).join(", ")}
                  </button>
                </td>
                <td className="px-4 py-3">
                  <button
                    onClick={() => handleToggleActive(u)}
                    className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                      u.isActive
                        ? "bg-emerald-500/15 text-emerald-300"
                        : "bg-slate-700/40 text-slate-400"
                    }`}
                  >
                    {u.isActive ? "Active" : "Disabled"}
                  </button>
                </td>
                <td className="px-4 py-3 text-slate-400">
                  {u.lastLoginAt ? new Date(u.lastLoginAt).toLocaleString() : "Never"}
                </td>
                <td className="px-4 py-3 text-right">
                  <button
                    onClick={() => handleDelete(u)}
                    className="rounded p-1.5 text-rose-400 hover:bg-rose-500/10"
                    title="Delete user"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
