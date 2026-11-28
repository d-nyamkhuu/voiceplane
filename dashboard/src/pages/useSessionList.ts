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
   * "keyset": pages with `cursor=` (when `X-Next-Cursor` is returned) or `before=`.
   * "limit": the gateway ignored `before` (older version), so "load more" re-fetches
   * the head with a larger `limit`.
   */
  mode: "keyset" | "limit";
  /** True once the gateway returned an `X-Next-Cursor` header for this query. */
  serverCursorSupported: boolean;
  /** Opaque `X-Next-Cursor` value for the next page (when `serverCursorSupported`). */
  nextCursor: string | null;
  /** True once pagination reached the end of the dataset for the current tail row. */
  endReached: boolean;
}

function emptyState(key: string): ListState {
  return {
    key,
    rows: [],
    loading: true,
    loadingMore: false,
    hasMore: false,
    error: null,
    mode: "keyset",
    serverCursorSupported: false,
    nextCursor: null,
    endReached: false
  };
}

function isAbort(err: unknown, signal: AbortSignal): boolean {
  return signal.aborted || (err instanceof DOMException && err.name === "AbortError");
}

/**
 * Server-filtered, keyset-paged session list for the Sessions page.
 *
 * Uses the gateway's exact microsecond `X-Next-Cursor` header + `?cursor=` query
 * parameter when supported, falls back to `?before=<startedAtMs>:<sessionId>` for
 * intermediate gateways, and switches to growing `?limit=` only when a legacy
 * gateway ignores cursors altogether.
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
      // Never overlap a background poll with an in-flight head fetch or loadMore (which may
      // be switching paging mode or advancing the cursor).
      if (background && (headBusyRef.current || moreBusyRef.current)) return;
      if (!background && moreAbortRef.current) {
        moreAbortRef.current.abort();
        moreAbortRef.current = null;
        moreBusyRef.current = false;
      }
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
        const result = await api.listSessionsPage(undefined, {
          status: statusParam,
          search: searchParam,
          limit,
          signal: controller.signal
        });
        if (reqId !== headReqRef.current || controller.signal.aborted) return;
        const head = result.rows;
        update((prev) => {
          const rows = mergeHeadPage(prev.rows, head, limit);
          const full = head.length >= limit;
          const keptOlder = rows.length > head.length;
          const serverCursorSupported =
            prev.serverCursorSupported || result.hasCursorHeader || result.nextCursor !== null;

          let hasMore: boolean;
          let nextCursor = prev.nextCursor;
          let endReached = prev.endReached;

          if (prev.mode === "limit") {
            hasMore = full && limit < SESSIONS_MAX_LIMIT;
            nextCursor = null;
            endReached = !hasMore;
          } else if (serverCursorSupported) {
            if (keptOlder) {
              // Older pages already loaded beyond this head window keep their tail cursor.
              hasMore = prev.hasMore;
            } else if (!full) {
              nextCursor = null;
              hasMore = false;
              endReached = true;
            } else {
              nextCursor = result.nextCursor;
              hasMore = Boolean(result.nextCursor);
              endReached = !hasMore;
            }
          } else {
            nextCursor = null;
            if (!full) {
              hasMore = false;
              endReached = true;
            } else if (keptOlder || limit > SESSIONS_PAGE_SIZE) {
              hasMore = prev.hasMore;
            } else if (
              prev.endReached &&
              prev.rows.length > 0 &&
              head.length > 0 &&
              head[head.length - 1].sessionId === prev.rows[prev.rows.length - 1].sessionId
            ) {
              // At an exact multiple of SESSIONS_PAGE_SIZE where the end was already reached
              // and the tail hasn't moved, do not flip hasMore back to true.
              hasMore = false;
              endReached = true;
            } else {
              hasMore = true;
              endReached = false;
            }
          }

          return {
            ...prev,
            rows,
            hasMore,
            serverCursorSupported,
            nextCursor,
            endReached,
            loading: false,
            loadingMore: background ? prev.loadingMore : false,
            error: null
          };
        });
      } catch (err) {
        if (reqId !== headReqRef.current || isAbort(err, controller.signal)) return;
        update((prev) => ({
          ...prev,
          loading: false,
          loadingMore: background ? prev.loadingMore : false,
          error: reportError(err)
        }));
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
    // Abort any in-flight head poll so a stale head response cannot clobber this page append
    // or a legacy limit-mode switch.
    headAbortRef.current?.abort();
    headReqRef.current += 1;
    headBusyRef.current = false;

    moreBusyRef.current = true;
    moreAbortRef.current?.abort();
    const controller = new AbortController();
    moreAbortRef.current = controller;
    const signal = controller.signal;
    update((prev) => ({ ...prev, loadingMore: true }));

    const growLimit = async (loaded: number) => {
      const limit = Math.min(SESSIONS_MAX_LIMIT, loaded + SESSIONS_PAGE_SIZE);
      const result = await api.listSessionsPage(undefined, {
        status: statusParam,
        search: searchParam,
        limit,
        signal
      });
      if (signal.aborted) return;
      const all = result.rows;
      const hasMore = all.length >= limit && limit < SESSIONS_MAX_LIMIT;
      update((prev) => ({
        ...prev,
        mode: "limit",
        rows: all,
        hasMore,
        nextCursor: null,
        endReached: !hasMore,
        error: null
      }));
    };

    try {
      if (current.mode === "limit") {
        await growLimit(current.rows.length);
        return;
      }

      if (current.serverCursorSupported && current.nextCursor) {
        const result = await api.listSessionsPage(undefined, {
          status: statusParam,
          search: searchParam,
          cursor: current.nextCursor,
          limit: SESSIONS_PAGE_SIZE,
          signal
        });
        if (signal.aborted) return;
        const nextCursor = result.nextCursor;
        const hasMore = Boolean(nextCursor);
        update((prev) => ({
          ...prev,
          rows: appendPage(prev.rows, result.rows),
          serverCursorSupported: true,
          nextCursor,
          hasMore,
          endReached: !hasMore,
          error: null
        }));
        return;
      }

      const cursor = sessionCursor(current.rows[current.rows.length - 1]);
      const result = await api.listSessionsPage(undefined, {
        status: statusParam,
        search: searchParam,
        before: cursor,
        limit: SESSIONS_PAGE_SIZE,
        signal
      });
      if (signal.aborted) return;
      const page = result.rows;
      if (cursorWasIgnored(page, cursor, new Set(current.rows.map((r) => r.sessionId)))) {
        await growLimit(current.rows.length);
        return;
      }
      const serverCursorSupported = result.hasCursorHeader || result.nextCursor !== null;
      const hasMore = serverCursorSupported
        ? Boolean(result.nextCursor)
        : page.length >= SESSIONS_PAGE_SIZE;
      update((prev) => ({
        ...prev,
        rows: appendPage(prev.rows, page),
        serverCursorSupported: prev.serverCursorSupported || serverCursorSupported,
        nextCursor: serverCursorSupported ? result.nextCursor : null,
        hasMore,
        endReached: !hasMore,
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
