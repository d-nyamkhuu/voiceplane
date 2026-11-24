import React, { useState } from "react";
import { Eye, EyeOff, Lock, Radio, Shield } from "lucide-react";
import { api, formatApiError, type AuthConfig } from "../api/client";

interface Props {
  config: AuthConfig | null;
  onSuccess: () => void;
  onCancel?: () => void;
}

export function Login({ config, onSuccess, onCancel }: Props) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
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
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 bg-[radial-gradient(#e2e8f0_1px,transparent_1px)] [background-size:20px_20px] p-4">
      <div className="w-full max-w-md space-y-6 rounded-2xl border border-slate-200 bg-white p-8 shadow-xl shadow-slate-900/5">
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
          <div
            role="alert"
            className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-xs text-rose-700"
          >
            {error}
          </div>
        )}

        {(config?.oauth2Enabled || config?.samlEnabled) && (
          <div className="space-y-3">
            {config.oauth2Enabled && config.oauth2LoginUrl && (
              <a
                href={config.oauth2LoginUrl}
                className="flex w-full items-center justify-center gap-2 rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-semibold text-white shadow-2xs transition hover:bg-indigo-700"
              >
                <Shield className="h-4 w-4" />
                Continue with {config.oauth2ProviderName || "SSO (OAuth2/OIDC)"}
              </a>
            )}
            {config.samlEnabled && config.samlLoginUrl && (
              <a
                href={config.samlLoginUrl}
                className="flex w-full items-center justify-center gap-2 rounded-lg border border-indigo-200 bg-indigo-50 px-4 py-2.5 text-sm font-semibold text-indigo-700 shadow-2xs transition hover:bg-indigo-100"
              >
                <Shield className="h-4 w-4 shrink-0" />
                <span className="truncate">
                  Continue with {config.samlProviderName || "Enterprise SSO"}
                </span>
                <span className="shrink-0 rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-bold tracking-wide text-indigo-700 uppercase">
                  SAML 2.0
                </span>
              </a>
            )}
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
                autoComplete="username"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@company.com"
                required
                className="mt-1.5 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 shadow-2xs placeholder:text-slate-400"
              />
            </label>
            <div className="space-y-1.5 text-xs">
              <label htmlFor="login-password" className="block font-medium text-slate-700">
                Password
              </label>
              <div className="relative">
                <input
                  id="login-password"
                  type={showPassword ? "text" : "password"}
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="••••••••"
                  required
                  className="w-full rounded-lg border border-slate-300 bg-white py-2 pr-10 pl-3 text-sm text-slate-900 shadow-2xs placeholder:text-slate-400"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? "Hide password" : "Show password"}
                  className="absolute top-1/2 right-2 flex h-7 w-7 -translate-y-1/2 items-center justify-center rounded-md text-slate-400 hover:bg-slate-100 hover:text-slate-700"
                >
                  {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                </button>
              </div>
            </div>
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

        {(config?.oauth2Enabled || config?.samlEnabled || (onCancel && !config?.authRequired)) && (
          <div className="flex items-center justify-between border-t border-slate-200 pt-4 text-[11px] text-slate-500">
            <span>
              {config?.samlEnabled && config?.oauth2Enabled
                ? "OAuth2/OIDC + SAML 2.0 SSO enabled"
                : config?.samlEnabled
                  ? `SAML 2.0 SSO enabled (${config.samlProviderName || "Enterprise"})`
                  : config?.oauth2Enabled
                    ? `Single Sign-On enabled (${config.oauth2ProviderName || "OIDC"})`
                    : "Local authentication mode"}
            </span>
            {onCancel && !config?.authRequired && (
              <button
                type="button"
                onClick={onCancel}
                className="font-medium text-indigo-600 hover:text-indigo-700"
              >
                Back to dashboard
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
