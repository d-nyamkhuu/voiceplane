import { useCallback, useEffect, useState } from "react";
import {
  api,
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
  const [projects, setProjects] = useState<ProjectRecord[]>([]);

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
    try {
      const cfg = await api.getAuthConfig();
      setAuthConfig(cfg);
      try {
        const me = await api.getAuthMe();
        setAuthMe(me);
        const needsLogin = cfg.authRequired && !me.authenticated;
        setShowLogin(needsLogin);
        if (!needsLogin) {
          await loadProjects(me);
        }
      } catch {
        setAuthMe(null);
        setShowLogin(true);
      }
    } catch {
      // Gateway temporarily unreachable
    }
  }, [loadProjects]);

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

  return { authConfig, authMe, showLogin, setShowLogin, projects, checkAuth, markSignedOut };
}
