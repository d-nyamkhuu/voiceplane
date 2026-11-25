import { useCallback, useEffect, useState } from "react";
import {
  api,
  formatApiError,
  getActiveNamespace,
  setActiveNamespace,
  type AuthConfig,
  type AuthMeResponse,
  type ProjectRecord
} from "../api/client";
import { readRouteFromUrl, writeRouteToUrl } from "./routing";

/**
 * Auth config, the signed-in user, the login gate and the org (project) list.
 *
 * `setActiveNs` must be a stable state setter: when the persisted namespace is
 * not one the user may see, the project loader falls back to a valid one.
 */
export function useAuthSession(setActiveNs: (ns: string) => void) {
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null);
  const [authMe, setAuthMe] = useState<AuthMeResponse | null>(null);
  const [showLogin, setShowLogin] = useState(false);
  const [authChecked, setAuthChecked] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [projects, setProjects] = useState<ProjectRecord[]>([]);

  const syncAllowedNamespace = useCallback(
    (me: AuthMeResponse | null) => {
      if (!me) return;
      const allowed = me.user.allowedNamespaces || ["*"];
      const isSysAdmin = me.user.role === "system_admin";
      const current = getActiveNamespace();
      if (!isSysAdmin && !allowed.includes("*") && allowed.length > 0 && !allowed.includes(current)) {
        const firstAllowed = allowed[0];
        setActiveNamespace(firstAllowed);
        setActiveNs(firstAllowed);
        writeRouteToUrl(readRouteFromUrl().tab, firstAllowed, true);
      }
    },
    [setActiveNs]
  );

  const loadProjects = useCallback(
    async (me: AuthMeResponse | null) => {
      try {
        const list = await api.listProjects();
        setProjects(list);
        const defaultNs = me?.defaultNamespace || "voiceplane-agents";
        const allowed = me?.user.allowedNamespaces || ["*"];
        const isSysAdmin = !me || me.user.role === "system_admin";
        const isAll = isSysAdmin || allowed.includes("*");
        const validNamespaces = new Set<string>([
          ...(isSysAdmin ? ["*"] : []),
          ...(isAll || allowed.includes(defaultNs) ? [defaultNs] : []),
          ...allowed.filter((ns) => ns !== "*"),
          ...list.map((p) => p.namespace)
        ]);
        const current = getActiveNamespace();
        if (!validNamespaces.has(current) && validNamespaces.size > 0) {
          const first = isSysAdmin ? defaultNs : Array.from(validNamespaces)[0];
          setActiveNamespace(first);
          setActiveNs(first);
          writeRouteToUrl(readRouteFromUrl().tab, first, true);
        }
      } catch {
        // ignore if unauthenticated
      }
    },
    [setActiveNs]
  );

  const checkAuth = useCallback(async () => {
    setAuthError(null);
    try {
      const cfg = await api.getAuthConfig();
      setAuthConfig(cfg);
      try {
        const me = await api.getAuthMe();
        setAuthMe(me);
        const needsLogin = cfg.authRequired && !me.authenticated;
        setShowLogin(needsLogin);
        if (!needsLogin) {
          // Switch activeNs before unlocking cluster polling so tenant users never hit a 403 flash.
          syncAllowedNamespace(me);
          await loadProjects(me);
        }
      } catch {
        setAuthMe(null);
        setShowLogin(true);
      }
    } catch (err) {
      setAuthError(formatApiError(err) || "Unable to reach Voiceplane gateway");
    } finally {
      setAuthChecked(true);
    }
  }, [loadProjects, syncAllowedNamespace]);

  useEffect(() => {
    void checkAuth();
  }, [checkAuth]);

  useEffect(() => {
    const handler = () => {
      void loadProjects(authMe);
    };
    window.addEventListener("voiceplane:projects-changed", handler);
    return () => window.removeEventListener("voiceplane:projects-changed", handler);
  }, [loadProjects, authMe]);

  /** Local half of logout (call after `api.logout()` resolves). */
  const markSignedOut = useCallback(() => {
    setAuthMe(null);
    setShowLogin(true);
  }, []);

  return {
    authConfig,
    authMe,
    authChecked,
    authError,
    showLogin,
    setShowLogin,
    projects,
    checkAuth,
    markSignedOut
  };
}
