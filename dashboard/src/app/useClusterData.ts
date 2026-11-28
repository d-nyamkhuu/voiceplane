import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  formatApiError,
  type AgentResponse,
  type ClusterOverview,
  type PodSummary,
  type SecretSetSummary,
  type SessionRecord
} from "../api/client";
import { basePollIntervalMs, usePoll } from "../hooks/usePoll";
import {
  OVERVIEW_SESSIONS_LIMIT,
  clusterResourcesFor,
  planKey,
  type ClusterResource
} from "./clusterResources";

/**
 * - "poll": a background tick. Live resources plus any `once` resource not yet
 *   loaded; skipped while another request is in flight (it never aborts one).
 * - "switch": the view's needs changed (tab, palette, drawer). Same set as a
 *   poll, but it replaces an in-flight request.
 * - "page": a page asked for fresh data after a mutation. Everything the view reads.
 * - "manual": the header Refresh / Retry button. Like "page", with the spinner.
 */
export type RefreshMode = "poll" | "switch" | "page" | "manual";

const EMPTY_AGENTS: AgentResponse[] = [];
const EMPTY_PODS: PodSummary[] = [];
const EMPTY_SESSIONS: SessionRecord[] = [];
const EMPTY_SECRETS: SecretSetSummary[] = [];

interface ClusterDataSnapshot {
  ns: string;
  overview: ClusterOverview | null;
  agents: AgentResponse[];
  pods: PodSummary[];
  sessions: SessionRecord[];
  secrets: SecretSetSummary[];
}

function emptyClusterData(ns: string): ClusterDataSnapshot {
  return {
    ns,
    overview: null,
    agents: EMPTY_AGENTS,
    pods: EMPTY_PODS,
    sessions: EMPTY_SESSIONS,
    secrets: EMPTY_SECRETS
  };
}

function fetchClusterPlan(
  wanted: ClusterResource[],
  signal: AbortSignal
): Promise<PromiseSettledResult<unknown>[]> {
  return Promise.allSettled(
    wanted.map((r): Promise<unknown> => {
      switch (r) {
        case "overview":
          return api.getOverview(signal);
        case "agents":
          return api.listAgents(signal);
        case "pods":
          return api.listPods(undefined, undefined, signal);
        case "sessions":
          return api.listSessions(undefined, { limit: OVERVIEW_SESSIONS_LIMIT, signal });
        case "secrets":
          return api.listSecrets(undefined, false, signal);
      }
    })
  );
}

/**
 * Dashboard-wide live data (overview, agents, pods, sessions, secrets), loaded
 * per page: only what the current tab reads is fetched and polled
 * (`clusterResourcesFor`). Polling is chained (no overlap), skipped while the
 * tab is hidden, backs off while the user is idle, and runs every 30s instead
 * of 4s on the "All Organizations" view.
 *
 * Cached data is tagged with the namespace it was fetched for (`clusterData.ns`)
 * so switching orgs immediately returns empty collections for the new org and
 * never leaks previous-org resources into cross-tenant actions.
 */
export function useClusterData({
  authChecked,
  showLogin,
  canOperate,
  activeNs,
  tab,
  paletteOpen = false,
  logDrawerOpen = false,
  onUnauthorized
}: {
  authChecked: boolean;
  showLogin: boolean;
  canOperate: boolean;
  activeNs: string;
  tab: string;
  paletteOpen?: boolean;
  logDrawerOpen?: boolean;
  onUnauthorized: () => void;
}) {
  const [clusterData, setClusterData] = useState<ClusterDataSnapshot>(() =>
    emptyClusterData(activeNs)
  );
  // For `settled.ns`: `done` = settled (loaded or failed; drives initialLoading),
  // `ok` = loaded successfully (a `once` resource is skipped by polls only once it is ok).
  const [settled, setSettled] = useState<{
    ns: string;
    done: ReadonlySet<ClusterResource>;
    ok: ReadonlySet<ClusterResource>;
  }>(() => ({ ns: activeNs, done: new Set(), ok: new Set() }));
  const refreshReqIdRef = useRef(0);
  const manualReqIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const inFlightRef = useRef(false);
  const [syncing, setSyncing] = useState(false);
  const [liveSyncPaused, setLiveSyncPaused] = useState(false);
  const [lastSyncedAt, setLastSyncedAt] = useState<Date | null>(null);
  const [errorState, setErrorState] = useState<{ ns: string; message: string } | null>(null);
  // Bumped by every manual refresh so pages that own their data can follow the header button.
  const [manualRefreshSeq, setManualRefreshSeq] = useState(0);

  const plan = useMemo(
    () => clusterResourcesFor(tab, { canOperate, paletteOpen, logDrawerOpen }),
    [tab, canOperate, paletteOpen, logDrawerOpen]
  );
  const currentPlanKey = planKey(plan);

  // Read by `refresh` and effects so identities stay stable across renders.
  const latestRef = useRef({ plan, activeNs, settled, onUnauthorized });
  useEffect(() => {
    latestRef.current = { plan, activeNs, settled, onUnauthorized };
  });

  const applySettledResults = useCallback(
    (ns: string, wanted: ClusterResource[], results: PromiseSettledResult<unknown>[]) => {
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
        latestRef.current.onUnauthorized();
        return;
      }

      // Within the same org, preserve previous data for any endpoint that transiently failed
      // rather than wiping UI to []; across orgs, start from a clean snapshot for `ns`.
      setClusterData((prev) => {
        const base = prev.ns === ns ? prev : emptyClusterData(ns);
        const next: ClusterDataSnapshot = { ...base };
        wanted.forEach((r, i) => {
          const res = results[i];
          if (res.status !== "fulfilled") return;
          switch (r) {
            case "overview":
              next.overview = res.value as ClusterOverview;
              break;
            case "agents":
              next.agents = res.value as AgentResponse[];
              break;
            case "pods":
              next.pods = res.value as PodSummary[];
              break;
            case "sessions":
              next.sessions = res.value as SessionRecord[];
              break;
            case "secrets":
              next.secrets = res.value as SecretSetSummary[];
              break;
          }
        });
        return next;
      });

      setSettled((prev) => {
        const same = prev.ns === ns;
        const done = new Set(same ? prev.done : []);
        const okNext = new Set(same ? prev.ok : []);
        wanted.forEach((r, i) => {
          done.add(r);
          if (results[i].status === "fulfilled") okNext.add(r);
        });
        return { ns, done, ok: okNext };
      });

      if (rejected.length > 0) {
        setErrorState({ ns, message: formatApiError(rejected[0].reason) });
      } else {
        setErrorState(null);
        setLastSyncedAt(new Date());
      }
    },
    []
  );

  const refresh = useCallback(
    async (mode: RefreshMode | boolean = "page") => {
      const m: RefreshMode = mode === true ? "manual" : mode === false ? "page" : mode;
      if (!authChecked || showLogin) return;
      if (m === "poll" && inFlightRef.current) return;
      const { plan: p, activeNs: ns, settled: s } = latestRef.current;
      const ok = s.ns === ns ? s.ok : new Set<ClusterResource>();
      const wanted: ClusterResource[] =
        m === "poll" || m === "switch"
          ? [...p.live, ...p.once.filter((r) => !ok.has(r))]
          : [...p.live, ...p.once];

      if (m === "manual") setManualRefreshSeq((n) => n + 1);
      if (wanted.length === 0) {
        if (m === "switch") setErrorState(null);
        return;
      }

      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const reqId = ++refreshReqIdRef.current;
      inFlightRef.current = true;
      if (m === "manual") {
        manualReqIdRef.current = reqId;
        setSyncing(true);
      }
      try {
        const signal = controller.signal;
        const results = await fetchClusterPlan(wanted, signal);
        if (reqId !== refreshReqIdRef.current || signal.aborted) return;
        applySettledResults(ns, wanted, results);
      } finally {
        if (reqId === refreshReqIdRef.current) inFlightRef.current = false;
        // Cleared by the manual request itself even when a poll or org switch superseded it.
        if (m === "manual" && reqId === manualReqIdRef.current) setSyncing(false);
      }
    },
    [authChecked, showLogin, applySettledResults]
  );

  // Initial / org-switch / view-plan fetch (separate from polling so toggling Pause never triggers a fetch)
  useEffect(() => {
    if (!authChecked || showLogin) return;
    const { plan: p, settled: s } = latestRef.current;
    const ok = s.ns === activeNs ? s.ok : new Set<ClusterResource>();
    const wanted: ClusterResource[] = [
      ...p.live,
      ...p.once.filter((r) => !ok.has(r))
    ];
    if (wanted.length === 0) return;

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++refreshReqIdRef.current;
    inFlightRef.current = true;
    const signal = controller.signal;

    void fetchClusterPlan(wanted, signal)
      .then((results) => {
        if (reqId !== refreshReqIdRef.current || signal.aborted) return;
        applySettledResults(activeNs, wanted, results);
      })
      .finally(() => {
        if (reqId === refreshReqIdRef.current) inFlightRef.current = false;
      });

    return () => {
      controller.abort();
      refreshReqIdRef.current += 1;
      inFlightRef.current = false;
    };
  }, [authChecked, showLogin, activeNs, currentPlanKey, applySettledResults]);

  const pollIntervalMs = basePollIntervalMs(activeNs);
  const pollTask = useCallback(() => refresh("poll"), [refresh]);
  usePoll(pollTask, {
    baseMs: pollIntervalMs,
    enabled: authChecked && !showLogin && !liveSyncPaused && plan.live.length > 0
  });

  // Never surface data or errors belonging to another namespace (or while signed out).
  const scopedData =
    !showLogin && clusterData.ns === activeNs ? clusterData : emptyClusterData(activeNs);
  const error =
    !showLogin && errorState && errorState.ns === activeNs ? errorState.message : null;

  // True until every resource the current view reads has settled for this org.
  const needed = [...plan.live, ...plan.once];
  const initialLoading =
    settled.ns !== activeNs ? needed.length > 0 : needed.some((r) => !settled.done.has(r));

  return {
    overview: scopedData.overview,
    agents: scopedData.agents,
    pods: scopedData.pods,
    sessions: scopedData.sessions,
    secrets: scopedData.secrets,
    initialLoading,
    syncing,
    lastSyncedAt,
    error,
    refresh,
    liveSyncPaused,
    setLiveSyncPaused,
    pollIntervalMs,
    manualRefreshSeq
  };
}
