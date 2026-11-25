import { useCallback, useEffect, useRef, useState } from "react";
import {
  api,
  formatApiError,
  type AgentResponse,
  type ClusterOverview,
  type PodSummary,
  type SecretSetSummary,
  type SessionRecord
} from "../api/client";

const POLL_INTERVAL_MS = 4000;

/**
 * The dashboard-wide live data (overview, agents, pods, sessions, secrets),
 * polled every 4s while signed in, the tab is visible and polling isn't paused.
 *
 * `activeNs` is only an effect dependency: switching org restarts the poll,
 * and the request-id guard drops the previous org's in-flight response.
 */
export function useClusterData({
  authChecked,
  showLogin,
  canOperate,
  activeNs,
  onUnauthorized
}: {
  authChecked: boolean;
  showLogin: boolean;
  canOperate: boolean;
  activeNs: string;
  onUnauthorized: () => void;
}) {
  const [overview, setOverview] = useState<ClusterOverview | null>(null);
  const [agents, setAgents] = useState<AgentResponse[]>([]);
  const [pods, setPods] = useState<PodSummary[]>([]);
  const [sessions, setSessions] = useState<SessionRecord[]>([]);
  const [secrets, setSecrets] = useState<SecretSetSummary[]>([]);
  const refreshReqIdRef = useRef(0);
  const [initialLoading, setInitialLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [liveSyncPaused, setLiveSyncPaused] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Held in a ref so an inline callback doesn't change `refresh`'s identity
  // (which would restart the poll effect on every render).
  const onUnauthorizedRef = useRef(onUnauthorized);
  onUnauthorizedRef.current = onUnauthorized;

  const refresh = useCallback(
    async (manual = false) => {
      if (!authChecked || showLogin) return;
      const reqId = ++refreshReqIdRef.current;
      if (manual) setSyncing(true);
      try {
        const [ov, ag, pd, se, sc] = await Promise.all([
          api.getOverview(),
          api.listAgents().catch(() => []),
          api.listPods().catch(() => []),
          api.listSessions().catch(() => []),
          canOperate ? api.listSecrets().catch(() => []) : Promise.resolve([])
        ]);
        if (reqId !== refreshReqIdRef.current) return;
        setOverview(ov);
        setAgents(ag);
        setPods(pd);
        setSessions(se);
        setSecrets(sc);
        setError(null);
        setLastSyncedAt(new Date());
      } catch (err) {
        if (reqId !== refreshReqIdRef.current) return;
        const raw = err instanceof Error ? err.message : String(err);
        if (raw.startsWith("401:")) {
          onUnauthorizedRef.current();
        } else {
          setError(formatApiError(err));
        }
      } finally {
        if (reqId === refreshReqIdRef.current) {
          setInitialLoading(false);
          if (manual) setSyncing(false);
        }
      }
    },
    [authChecked, showLogin, canOperate]
  );

  useEffect(() => {
    if (!authChecked || showLogin) return;
    void refresh();
    const timer = setInterval(() => {
      if (!liveSyncPaused && document.visibilityState === "visible") {
        void refresh();
      }
    }, POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [refresh, authChecked, showLogin, activeNs, liveSyncPaused]);

  return {
    overview,
    agents,
    pods,
    sessions,
    secrets,
    initialLoading,
    syncing,
    lastSyncedAt,
    error,
    refresh,
    liveSyncPaused,
    setLiveSyncPaused
  };
}
