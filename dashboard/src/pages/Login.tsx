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
    <div className="flex min-h-screen items-center justify-center bg-slate-50 p-4">
      <div className="w-full max-w-md space-y-6 rounded-2xl border border-slate-200 bg-white p-8 shadow-lg">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-600 shadow-xs">
            <Radio className="h-5 w-5 text-white" />
          </div>
          <div>
            <h1 className="text-lg font-bold tracking-tight text-slate-900">pipecat-k8s</h1>
            <p className="text-xs text-slate-500">Self-Hosted Voice AI Control Plane</p>
          </div>
        </div>

        {error && (
          <div className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700">
            {error}
          </div>
        )}

        {config?.oauth2Enabled && config.oauth2LoginUrl && (
          <div className="space-y-3">
            <a
              href={config.oauth2LoginUrl}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
            >
              <Shield className="h-4 w-4" />
              Continue with {config.oauth2ProviderName || "SSO (OAuth2/OIDC)"}
            </a>
            {config.localLoginEnabled && (
              <div className="relative py-1 text-center text-[11px] text-slate-400">
                <div className="absolute inset-x-0 top-1/2 border-t border-slate-200" />
                <span className="relative bg-white px-2">or sign in with local account</span>
              </div>
            )}
          </div>
        )}

        {config?.localLoginEnabled !== false && (
          <form onSubmit={handleLocalLogin} className="space-y-4">
            <label className="block text-xs">
              <span className="font-medium text-slate-700">Email address</span>
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 shadow-2xs focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/20 focus:outline-none"
              />
            </label>
            <label className="block text-xs">
              <span className="font-medium text-slate-700">Password</span>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••"
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 shadow-2xs focus:border-indigo-500 focus:ring-2 focus:ring-indigo-500/20 focus:outline-none"
              />
            </label>
            <button
              type="submit"
              disabled={busy}
              className="flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white shadow-2xs transition hover:bg-indigo-700 disabled:opacity-50"
            >
              <Lock className="h-4 w-4" />
              {busy ? "Signing in..." : "Sign In"}
            </button>
          </form>
        )}

        <div className="flex items-center justify-between border-t border-slate-200 pt-4 text-[11px] text-slate-500">
          <span>
            {config?.oauth2Enabled
              ? `OAuth2/OIDC enabled (${config.oauth2ProviderName})`
              : "Configure PIPECAT_OAUTH2_ENABLED=true for SSO"}
          </span>
          {onCancel && !config?.authRequired && (
            <button
              onClick={onCancel}
              className="font-medium text-indigo-600 hover:text-indigo-700"
            >
              Back to dashboard
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
