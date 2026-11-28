import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, formatApiError, type SessionRecord } from "../api/client";
import { usePoll } from "../hooks/usePoll";
import {
  appendPage,
  cursorWasIgnored,
  matchesSessionFilter,
  mergeHeadPage,
  sessionCursor
} from "./sessionList";

export const SESSIONS_PAGE_SIZE = 50;
/** The gateway's `limit` ceiling (`le=1000`). */
export const SESSIONS_MAX_LIMIT = 1000;

interface ListState {
  key: string;
  rows: SessionRecord[];
  loading: boolean;
  loadingMore: boolean;
  hasMore: boolean;
  error: string | null;
  /**
   * "keyset": pages with `before=`. "limit": the gateway ignored `before`
   * (older version), so "load more" re-fetches the head with a larger `limit`.
   */
  mode: "keyset" | "limit";
}

function emptyState(key: string): ListState {
  return {
    key,
    rows: [],
    loading: true,
    loadingMore: false,
    hasMore: false,
    error: null,
    mode: "keyset"
  };
}

function isAbort(err: unknown, signal: AbortSignal): boolean {
  return signal.aborted || (err instanceof DOMException && err.name === "AbortError");
}

/**
 * Server-filtered, keyset-paged session list for the Sessions page.
 *
 * Sends `GET /v1/sessions?status=&search=&limit=` for the head (polled) and
 * adds `before=<startedAtMs>:<sessionId>` for "load more". Works against older
 * gateways: an ignored `search` is covered by the client-side filter, and an
 * ignored `before` switches to growing `limit`.
 */
export function useSessionList({
  activeNs,
  status,
  search,
  paused,
  pollIntervalMs,
  refreshSeq,
  onUnauthorized
}: {
  activeNs: string;
  status: string;
  search: string;
  paused: boolean;
  pollIntervalMs: number;
  refreshSeq: number;
  /** Called on a 401 so an expired session reaches the login screen. */
  onUnauthorized?: () => void;
}) {
  const statusParam = status === "all" ? undefined : status;
  const searchParam = search.trim() || undefined;
  const key = `${activeNs}\u0000${status}\u0000${searchParam ?? ""}`;

  const [stored, setStored] = useState<ListState>(() => emptyState(key));
  // A filter change shows a fresh (loading) list straight away, without an extra render.
  const state = stored.key === key ? stored : emptyState(key);
  const stateRef = useRef(state);
  const onUnauthorizedRef = useRef(onUnauthorized);
  useEffect(() => {
    stateRef.current = state;
    onUnauthorizedRef.current = onUnauthorized;
  });
  const reportError = useCallback((err: unknown): string => {
    const msg = formatApiError(err);
    if (err instanceof Error && err.message.startsWith("401:")) onUnauthorizedRef.current?.();
    return msg;
  }, []);

  const headReqRef = useRef(0);
  const headAbortRef = useRef<AbortController | null>(null);
  const headBusyRef = useRef(false);
  const moreAbortRef = useRef<AbortController | null>(null);
  const moreBusyRef = useRef(false);

  const update = useCallback(
    (fn: (prev: ListState) => ListState) =>
      setStored((prev) => fn(prev.key === key ? prev : emptyState(key))),
    [key]
  );

  const loadHead = useCallback(
    async (background: boolean) => {
      if (background && headBusyRef.current) return;
      headAbortRef.current?.abort();
      const controller = new AbortController();
      headAbortRef.current = controller;
      const reqId = ++headReqRef.current;
      headBusyRef.current = true;
      const current = stateRef.current.key === key ? stateRef.current : emptyState(key);
      // Background polls fetch only the newest page. An explicit reload (after Stop / recording
      // toggles, or the header Refresh) re-reads every row already loaded, so a row reached via
      // "load older" doesn't keep a stale status. The limit-mode fallback always does this.
      const windowLimit = Math.min(
        SESSIONS_MAX_LIMIT,
        Math.max(SESSIONS_PAGE_SIZE, current.rows.length)
      );
      const limit = current.mode === "limit" || !background ? windowLimit : SESSIONS_PAGE_SIZE;
      try {
        const head = await api.listSessions(undefined, {
          status: statusParam,
          search: searchParam,
          limit,
          signal: controller.signal
        });
        if (reqId !== headReqRef.current || controller.signal.aborted) return;
        update((prev) => {
          const rows = mergeHeadPage(prev.rows, head, limit);
          const full = head.length >= limit;
          const hasMore =
            prev.mode === "limit"
              ? full && limit < SESSIONS_MAX_LIMIT
              : !full
                ? false
                : limit > SESSIONS_PAGE_SIZE || rows.length > head.length
                  ? prev.hasMore
                  : true;
          return { ...prev, rows, hasMore, loading: false, error: null };
        });
      } catch (err) {
        if (reqId !== headReqRef.current || isAbort(err, controller.signal)) return;
        update((prev) => ({ ...prev, loading: false, error: reportError(err) }));
      } finally {
        if (reqId === headReqRef.current) headBusyRef.current = false;
      }
    },
    [key, statusParam, searchParam, update, reportError]
  );

  const loadMore = useCallback(async () => {
    const current = stateRef.current;
    if (current.key !== key || moreBusyRef.current || !current.hasMore || current.rows.length === 0) {
      return;
    }
    moreBusyRef.current = true;
    moreAbortRef.current?.abort();
    const controller = new AbortController();
    moreAbortRef.current = controller;
    const signal = controller.signal;
    update((prev) => ({ ...prev, loadingMore: true }));

    const growLimit = async (loaded: number) => {
      const limit = Math.min(SESSIONS_MAX_LIMIT, loaded + SESSIONS_PAGE_SIZE);
      const all = await api.listSessions(undefined, {
        status: statusParam,
        search: searchParam,
        limit,
        signal
      });
      if (signal.aborted) return;
      update((prev) => ({
        ...prev,
        mode: "limit",
        rows: all,
        hasMore: all.length >= limit && limit < SESSIONS_MAX_LIMIT,
        error: null
      }));
    };

    try {
      if (current.mode === "limit") {
        await growLimit(current.rows.length);
        return;
      }
      const cursor = sessionCursor(current.rows[current.rows.length - 1]);
      const page = await api.listSessions(undefined, {
        status: statusParam,
        search: searchParam,
        before: cursor,
        limit: SESSIONS_PAGE_SIZE,
        signal
      });
      if (signal.aborted) return;
      if (cursorWasIgnored(page, cursor, new Set(current.rows.map((r) => r.sessionId)))) {
        await growLimit(current.rows.length);
        return;
      }
      update((prev) => ({
        ...prev,
        rows: appendPage(prev.rows, page),
        hasMore: page.length >= SESSIONS_PAGE_SIZE,
        error: null
      }));
    } catch (err) {
      if (isAbort(err, signal)) return;
      update((prev) => ({ ...prev, error: reportError(err) }));
    } finally {
      if (moreAbortRef.current === controller) {
        moreBusyRef.current = false;
        update((prev) => ({ ...prev, loadingMore: false }));
      }
    }
  }, [key, statusParam, searchParam, update, reportError]);

  // Load the head whenever the org or filter changes; drop the old filter's requests.
  useEffect(() => {
    void loadHead(false);
    return () => {
      headAbortRef.current?.abort();
      headReqRef.current += 1;
      headBusyRef.current = false;
      moreAbortRef.current?.abort();
      moreAbortRef.current = null;
      moreBusyRef.current = false;
    };
  }, [loadHead]);

  // Follow the header Refresh button.
  const lastRefreshSeqRef = useRef(refreshSeq);
  useEffect(() => {
    if (refreshSeq === lastRefreshSeqRef.current) return;
    lastRefreshSeqRef.current = refreshSeq;
    void loadHead(false);
  }, [refreshSeq, loadHead]);

  const pollHead = useCallback(() => loadHead(true), [loadHead]);
  usePoll(pollHead, { baseMs: pollIntervalMs, enabled: !paused });

  const visibleRows = useMemo(
    () => state.rows.filter((r) => matchesSessionFilter(r, status, search)),
    [state.rows, status, search]
  );

  const reload = useCallback(() => loadHead(false), [loadHead]);

  return {
    rows: state.rows,
    visibleRows,
    loading: state.loading,
    loadingMore: state.loadingMore,
    hasMore: state.hasMore,
    error: state.error,
    pagingFallback: state.mode === "limit",
    reload,
    loadMore
  };
}
