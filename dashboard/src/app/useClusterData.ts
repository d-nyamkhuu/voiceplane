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
  const abortRef = useRef<AbortController | null>(null);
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
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const reqId = ++refreshReqIdRef.current;
      if (manual) setSyncing(true);
      try {
        const [ovRes, agRes, pdRes, seRes, scRes] = await Promise.allSettled([
          api.getOverview(controller.signal),
          api.listAgents(controller.signal),
          api.listPods(undefined, undefined, controller.signal),
          api.listSessions(undefined, { signal: controller.signal }),
          canOperate ? api.listSecrets(undefined, false, controller.signal) : Promise.resolve([])
        ]);
        if (reqId !== refreshReqIdRef.current || controller.signal.aborted) return;

        const results = [ovRes, agRes, pdRes, seRes, scRes];
        const rejected = results.filter(
          (r): r is PromiseRejectedResult =>
            r.status === "rejected" &&
            !(r.reason instanceof DOMException && r.reason.name === "AbortError")
        );
        const unauthorized = rejected.find((r) => {
          const raw = r.reason instanceof Error ? r.reason.message : String(r.reason);
          return raw.startsWith("401:");
        });
        if (unauthorized) {
          onUnauthorizedRef.current();
          return;
        }

        // Preserve previous data for any endpoint that transiently failed rather than wiping UI to []
        if (ovRes.status === "fulfilled") setOverview(ovRes.value);
        if (agRes.status === "fulfilled") setAgents(agRes.value);
        if (pdRes.status === "fulfilled") setPods(pdRes.value);
        if (seRes.status === "fulfilled") setSessions(seRes.value);
        if (scRes.status === "fulfilled") setSecrets(scRes.value);

        if (rejected.length > 0) {
          setError(formatApiError(rejected[0].reason));
        } else {
          setError(null);
          setLastSyncedAt(new Date());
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

  // Initial / org-switch fetch (separate from polling so toggling Pause never triggers a fetch)
  useEffect(() => {
    if (!authChecked || showLogin) return;
    void refresh();
    return () => {
      abortRef.current?.abort();
      refreshReqIdRef.current += 1;
    };
  }, [refresh, authChecked, showLogin, activeNs]);

  // Non-overlapping chained timeout polling when active and visible
  useEffect(() => {
    if (!authChecked || showLogin || liveSyncPaused) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const schedule = () => {
      if (cancelled) return;
      timer = setTimeout(async () => {
        if (cancelled) return;
        if (document.visibilityState === "visible") {
          await refresh();
        }
        schedule();
      }, POLL_INTERVAL_MS);
    };

    schedule();
    return () => {
      cancelled = true;
      if (timer !== null) clearTimeout(timer);
    };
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
