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

interface LoadedAuthState {
  cfg: AuthConfig;
  me: AuthMeResponse | null;
  needsLogin: boolean;
  projects: ProjectRecord[];
}

async function fetchAuthState(): Promise<LoadedAuthState> {
  const cfg = await api.getAuthConfig();
  try {
    const me = await api.getAuthMe();
    const needsLogin = cfg.authRequired && !me.authenticated;
    let projects: ProjectRecord[] = [];
    if (!needsLogin) {
      try {
        projects = await api.listProjects();
      } catch {
        // ignore if unauthenticated
      }
    }
    return { cfg, me, needsLogin, projects };
  } catch {
    return { cfg, me: null, needsLogin: true, projects: [] };
  }
}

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
    (me: AuthMeResponse | null, list?: ProjectRecord[]) => {
      if (!me) return;
      const defaultNs = me.defaultNamespace || "voiceplane-agents";
      const allowed = me.user.allowedNamespaces || ["*"];
      const isSysAdmin = me.user.role === "system_admin";
      const isAll = isSysAdmin || allowed.includes("*");
      const current = getActiveNamespace();

      if (list) {
        const validNamespaces = new Set<string>([
          ...(isSysAdmin ? ["*"] : []),
          ...(isAll || allowed.includes(defaultNs) ? [defaultNs] : []),
          ...allowed.filter((ns) => ns !== "*"),
          ...list.map((p) => p.namespace)
        ]);
        if (!validNamespaces.has(current) && validNamespaces.size > 0) {
          const first = isSysAdmin ? defaultNs : Array.from(validNamespaces)[0];
          setActiveNamespace(first);
          setActiveNs(first);
          writeRouteToUrl(readRouteFromUrl().tab, first, true);
        }
        return;
      }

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
        syncAllowedNamespace(me, list);
      } catch {
        // ignore if unauthenticated
      }
    },
    [syncAllowedNamespace]
  );

  const applyLoadedAuth = useCallback(
    (loaded: LoadedAuthState) => {
      setAuthError(null);
      setAuthConfig(loaded.cfg);
      setAuthMe(loaded.me);
      if (!loaded.needsLogin) {
        // Switch activeNs and store projects BEFORE clearing showLogin so cluster polling
        // never fires a 403 flash or double-fetch on an unauthorized namespace.
        setProjects(loaded.projects);
        syncAllowedNamespace(loaded.me);
        syncAllowedNamespace(loaded.me, loaded.projects);
      }
      setShowLogin(loaded.needsLogin);
      setAuthChecked(true);
    },
    [syncAllowedNamespace]
  );

  const checkAuth = useCallback(async () => {
    setAuthError(null);
    try {
      const loaded = await fetchAuthState();
      applyLoadedAuth(loaded);
    } catch (err) {
      setAuthError(formatApiError(err) || "Unable to reach Voiceplane gateway");
      setAuthChecked(true);
    }
  }, [applyLoadedAuth]);

  useEffect(() => {
    let cancelled = false;
    void fetchAuthState()
      .then((loaded) => {
        if (!cancelled) applyLoadedAuth(loaded);
      })
      .catch((err) => {
        if (!cancelled) {
          setAuthError(formatApiError(err) || "Unable to reach Voiceplane gateway");
          setAuthChecked(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [applyLoadedAuth]);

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
