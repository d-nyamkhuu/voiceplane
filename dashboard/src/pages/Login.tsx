import React, { useState } from "react";
import { Lock, Radio, Shield } from "lucide-react";
import { api, type AuthConfig } from "../api/client";

interface Props {
  config: AuthConfig | null;
  onSuccess: () => void;
  onCancel?: () => void;
}

export function Login({ config, onSuccess, onCancel }: Props) {
  const [email, setEmail] = useState("admin@pipecat.local");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function handleLocalLogin(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.login(email.trim(), password);
      onSuccess();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-950 p-4">
      <div className="w-full max-w-md space-y-6 rounded-2xl border border-slate-800 bg-slate-900/80 p-8 shadow-xl">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-sky-600">
            <Radio className="h-5 w-5 text-white" />
          </div>
          <div>
            <h1 className="text-lg font-bold text-white">pipecat-kubernetes</h1>
            <p className="text-xs text-slate-400">Self-Hosted Voice AI Control Plane</p>
          </div>
        </div>

        {error && (
          <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-300">
            {error}
          </div>
        )}

        {config?.oauth2Enabled && config.oauth2LoginUrl && (
          <div className="space-y-3">
            <a
              href={config.oauth2LoginUrl}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-indigo-500"
            >
              <Shield className="h-4 w-4" />
              Continue with {config.oauth2ProviderName || "SSO (OAuth2/OIDC)"}
            </a>
            {config.localLoginEnabled && (
              <div className="relative py-1 text-center text-[11px] text-slate-500">
                <span className="bg-slate-900 px-2">or sign in with local account</span>
              </div>
            )}
          </div>
        )}

        {config?.localLoginEnabled !== false && (
          <form onSubmit={handleLocalLogin} className="space-y-4">
            <label className="block text-xs">
              <span className="text-slate-400">Email</span>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <label className="block text-xs">
              <span className="text-slate-400">Password</span>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                required
                className="mt-1 w-full rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-white"
              />
            </label>
            <button
              type="submit"
              disabled={busy}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-sky-600 px-4 py-2.5 text-sm font-semibold text-white hover:bg-sky-500 disabled:opacity-50"
            >
              <Lock className="h-4 w-4" />
              {busy ? "Signing in..." : "Sign In"}
            </button>
          </form>
        )}

        <div className="flex items-center justify-between border-t border-slate-800 pt-4 text-[11px] text-slate-500">
          <span>
            {config?.oauth2Enabled
              ? `OAuth2/OIDC enabled (${config.oauth2ProviderName})`
              : "Configure PIPECAT_OAUTH2_ENABLED=true for SSO"}
          </span>
          {onCancel && !config?.authRequired && (
            <button onClick={onCancel} className="text-sky-400 hover:text-sky-300">
              Back to dashboard
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
