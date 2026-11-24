import React, { useCallback, useEffect, useState } from "react";
import { Ban, Check, Copy, Key, Plus } from "lucide-react";
import { api, type ApiKeyCreated, type ApiKeyRecord, type UserRole } from "../api/client";

export function ApiKeys() {
  const [keys, setKeys] = useState<ApiKeyRecord[]>([]);
  const [name, setName] = useState("");
  const [keyType, setKeyType] = useState<"public" | "private">("public");
  const [role, setRole] = useState<UserRole>("operator");
  const [namespacesInput, setNamespacesInput] = useState("*");
  const [expiresInDays, setExpiresInDays] = useState("");
  const [createdKey, setCreatedKey] = useState<ApiKeyCreated | null>(null);
  const [copied, setCopied] = useState(false);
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

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const allowedNamespaces = namespacesInput
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const created = await api.createApiKey({
        name: name.trim(),
        keyType,
        role,
        expiresInDays: expiresInDays ? Number(expiresInDays) : null,
        allowedNamespaces: allowedNamespaces.length > 0 ? allowedNamespaces : ["*"]
      });
      setCreatedKey(created);
      setCopied(false);
      setName("");
      setNamespacesInput("*");
      await load();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleRevoke(k: ApiKeyRecord) {
    if (!confirm(`Revoke API key '${k.name}' (${k.keyPrefix}...)?`)) return;
    await api.revokeApiKey(k.id);
    await load();
  }

  async function copyKey() {
    if (!createdKey) return;
    await navigator.clipboard.writeText(createdKey.key);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-lg font-semibold text-white">API Keys</h1>
        <p className="text-xs text-slate-400">
          Create <strong>Public Keys</strong> (<code>pk_...</code>) for client{" "}
          <code>/v1/public/&#123;agent&#125;/start</code> calls and <strong>Private Keys</strong> (
          <code>sk_...</code>) for CI/CD, <code>pipecat-k8s</code> CLI, and official{" "}
          <code>pipecatcloud</code> SDK automation.
        </p>
      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
          {error}
        </div>
      )}

      {createdKey && (
        <div className="space-y-2 rounded-xl border border-emerald-500/40 bg-emerald-500/10 p-4">
          <div className="text-xs font-semibold text-emerald-300">
            API Key Created — Copy now! This secret will never be shown again.
          </div>
          <div className="flex items-center gap-2">
            <code className="flex-1 overflow-x-auto rounded bg-slate-950 px-3 py-2 font-mono text-xs text-emerald-200">
              {createdKey.key}
            </code>
            <button
              onClick={copyKey}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-semibold text-white hover:bg-emerald-500"
            >
              {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}

      <form
        onSubmit={handleCreate}
        className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5"
      >
        <div className="flex items-center gap-2 text-sm font-semibold text-white">
          <Key className="h-4 w-4 text-amber-400" /> Generate New API Key
        </div>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
          <input
            placeholder="Key label (e.g. web-client-prod)"
            value={name}
            onChange={(e) => setName(e.target.value)}
            required
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
          <select
            value={keyType}
            onChange={(e) => setKeyType(e.target.value as "public" | "private")}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          >
            <option value="public">Public Key (pk_ — /v1/public/*)</option>
            <option value="private">Private Key (sk_ — Management API)</option>
          </select>
          <select
            value={role}
            onChange={(e) => setRole(e.target.value as typeof role)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          >
            <option value="operator">Role: operator</option>
            <option value="viewer">Role: viewer</option>
            <option value="admin">Role: admin (org)</option>
            <option value="system_admin">Role: system_admin</option>
          </select>
          <input
            placeholder="Namespaces (* or ns1,ns2)"
            value={namespacesInput}
            onChange={(e) => setNamespacesInput(e.target.value)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-white"
            title="Comma-separated Kubernetes namespaces or * for all"
          />
          <input
            type="number"
            min={1}
            placeholder="Expires in days (optional)"
            value={expiresInDays}
            onChange={(e) => setExpiresInDays(e.target.value)}
            className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-xs text-white"
          />
        </div>
        <button
          type="submit"
          disabled={busy}
          className="inline-flex items-center gap-1.5 rounded-lg bg-sky-600 px-4 py-2 text-xs font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
        >
          <Plus className="h-4 w-4" /> Create API Key
        </button>
      </form>

      <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 bg-slate-950/60 text-slate-400">
            <tr>
              <th className="px-4 py-3 font-medium">Name</th>
              <th className="px-4 py-3 font-medium">Prefix</th>
              <th className="px-4 py-3 font-medium">Type</th>
              <th className="px-4 py-3 font-medium">Role</th>
              <th className="px-4 py-3 font-medium">Namespaces</th>
              <th className="px-4 py-3 font-medium">Last Used</th>
              <th className="px-4 py-3 font-medium">Status</th>
              <th className="px-4 py-3 text-right font-medium">Action</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70">
            {keys.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-4 py-8 text-center text-slate-500">
                  No API keys created yet.
                </td>
              </tr>
            ) : (
              keys.map((k) => (
                <tr key={k.id} className="hover:bg-slate-800/30">
                  <td className="px-4 py-3 font-medium text-white">{k.name}</td>
                  <td className="px-4 py-3 font-mono text-slate-300">{k.keyPrefix}••••</td>
                  <td className="px-4 py-3 uppercase text-indigo-300">{k.keyType}</td>
                  <td className="px-4 py-3 text-slate-300">{k.role}</td>
                  <td className="px-4 py-3 font-mono text-[11px] text-indigo-300">
                    {(k.allowedNamespaces || ["*"]).join(", ")}
                  </td>
                  <td className="px-4 py-3 text-slate-400">
                    {k.lastUsedAt ? new Date(k.lastUsedAt).toLocaleString() : "Never"}
                  </td>
                  <td className="px-4 py-3">
                    <span
                      className={`rounded-full px-2.5 py-0.5 text-[11px] font-medium ${
                        k.isRevoked
                          ? "bg-rose-500/15 text-rose-300"
                          : "bg-emerald-500/15 text-emerald-300"
                      }`}
                    >
                      {k.isRevoked ? "Revoked" : "Active"}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-right">
                    {!k.isRevoked && (
                      <button
                        onClick={() => handleRevoke(k)}
                        className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2.5 py-1 text-rose-300 hover:bg-rose-500/25"
                      >
                        <Ban className="h-3 w-3" /> Revoke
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
  );
}
