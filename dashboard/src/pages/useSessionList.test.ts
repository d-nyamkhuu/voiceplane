import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { api, type SessionPageResponse, type SessionRecord } from "../api/client";
import { sessionCursor } from "./sessionList";
import { SESSIONS_PAGE_SIZE, useSessionList } from "./useSessionList";

function rows(n: number, offset = 0): SessionRecord[] {
  return Array.from({ length: n }, (_, i) => {
    const k = offset + i;
    return {
      sessionId: `s${String(k).padStart(4, "0")}`,
      agentName: "bot",
      namespace: "ns",
      podName: "pod",
      revision: "r",
      transport: "livekit",
      status: "completed",
      // Newest first.
      startedAt: new Date(Date.UTC(2026, 10, 27, 12) - k * 1000).toISOString(),
      metadata: {}
    } satisfies SessionRecord;
  });
}

function legacyPage(data: SessionRecord[]): SessionPageResponse {
  return { rows: data, nextCursor: null, hasCursorHeader: false };
}

function cursorPage(data: SessionRecord[], nextCursor: string | null): SessionPageResponse {
  return { rows: data, nextCursor, hasCursorHeader: true };
}

const baseProps = {
  activeNs: "ns",
  status: "all",
  search: "",
  paused: true,
  pollIntervalMs: 4000,
  refreshSeq: 0
};

describe("useSessionList", () => {
  it("sends status, search and limit to the server", async () => {
    const spy = vi.spyOn(api, "listSessionsPage").mockResolvedValue(legacyPage([]));
    renderHook(() => useSessionList({ ...baseProps, status: "active", search: " sess " }));
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(spy.mock.calls[0][1]).toMatchObject({
      status: "active",
      search: "sess",
      limit: SESSIONS_PAGE_SIZE
    });
    expect(spy.mock.calls[0][1]?.before).toBeUndefined();
    expect(spy.mock.calls[0][1]?.cursor).toBeUndefined();
  });

  it("pages with X-Next-Cursor and ?cursor= on modern gateways", async () => {
    const page1 = rows(SESSIONS_PAGE_SIZE);
    const page2 = rows(SESSIONS_PAGE_SIZE, SESSIONS_PAGE_SIZE);
    const spy = vi
      .spyOn(api, "listSessionsPage")
      .mockResolvedValueOnce(cursorPage(page1, "cur-page-2"))
      .mockResolvedValueOnce(cursorPage(page2, null));

    const { result } = renderHook(() => useSessionList(baseProps));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.hasMore).toBe(true);

    await act(async () => {
      await result.current.loadMore();
    });
    expect(spy.mock.calls[1][1]).toMatchObject({
      cursor: "cur-page-2",
      limit: SESSIONS_PAGE_SIZE
    });
    expect(spy.mock.calls[1][1]?.before).toBeUndefined();
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE * 2);
    // Exact multiple of 50 with null X-Next-Cursor stops paging immediately.
    expect(result.current.hasMore).toBe(false);
    expect(result.current.pagingFallback).toBe(false);
  });

  it("omits status for 'all' and pages with before= on older gateways", async () => {
    const page1 = rows(SESSIONS_PAGE_SIZE);
    const page2 = rows(10, SESSIONS_PAGE_SIZE);
    const spy = vi
      .spyOn(api, "listSessionsPage")
      .mockResolvedValueOnce(legacyPage(page1))
      .mockResolvedValueOnce(legacyPage(page2));
    const { result } = renderHook(() => useSessionList(baseProps));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(spy.mock.calls[0][1]?.status).toBeUndefined();
    expect(result.current.hasMore).toBe(true);

    await act(async () => {
      await result.current.loadMore();
    });
    expect(spy.mock.calls[1][1]).toMatchObject({
      before: sessionCursor(page1[page1.length - 1]),
      limit: SESSIONS_PAGE_SIZE
    });
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 10);
    expect(result.current.hasMore).toBe(false);
    expect(result.current.pagingFallback).toBe(false);
  });

  it("does not trip legacy fallback on same-ms cursor echo at exact 50 sessions or re-enable hasMore on poll", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const exact50 = rows(SESSIONS_PAGE_SIZE);
      const spy = vi
        .spyOn(api, "listSessionsPage")
        .mockResolvedValueOnce(legacyPage(exact50))
        // Gateway widens before= by +999us and echoes only the last row.
        .mockResolvedValueOnce(legacyPage([exact50[exact50.length - 1]]))
        // Subsequent background poll returns the exact same 50 rows.
        .mockResolvedValueOnce(legacyPage(exact50));

      const { result } = renderHook(() =>
        useSessionList({ ...baseProps, paused: false, pollIntervalMs: 1000 })
      );
      await waitFor(() => expect(result.current.loading).toBe(false));
      expect(result.current.hasMore).toBe(true);

      await act(async () => {
        await result.current.loadMore();
      });
      expect(result.current.pagingFallback).toBe(false);
      expect(result.current.hasMore).toBe(false);
      expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE);

      // Advance into the next background poll tick.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1100);
      });
      expect(spy).toHaveBeenCalledTimes(3);
      expect(result.current.hasMore).toBe(false);
      expect(result.current.pagingFallback).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("falls back to a growing limit when an older gateway ignores before=", async () => {
    const all = rows(SESSIONS_PAGE_SIZE + 20);
    const spy = vi.spyOn(api, "listSessionsPage").mockImplementation(async (_agent, opts) =>
      // Old gateway: ignores `before` and `search`, honours `limit`.
      legacyPage(all.slice(0, opts?.limit ?? 100))
    );
    const { result } = renderHook(() => useSessionList(baseProps));
    await waitFor(() => expect(result.current.loading).toBe(false));

    await act(async () => {
      await result.current.loadMore();
    });
    expect(spy.mock.calls[2][1]).toMatchObject({ limit: SESSIONS_PAGE_SIZE * 2 });
    expect(spy.mock.calls[2][1]?.before).toBeUndefined();
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 20);
    expect(result.current.pagingFallback).toBe(true);
    expect(result.current.hasMore).toBe(false);
  });

  it("aborts an in-flight head request when loadMore runs so stale head cannot clobber limit mode", async () => {
    const all = rows(SESSIONS_PAGE_SIZE + 15);
    let resolveStaleHead: ((v: SessionPageResponse) => void) | null = null;
    let callIdx = 0;

    vi.spyOn(api, "listSessionsPage").mockImplementation((_agent, opts) => {
      callIdx += 1;
      // 1: initial head
      if (callIdx === 1) return Promise.resolve(legacyPage(all.slice(0, SESSIONS_PAGE_SIZE)));
      // 2: explicit reload that hangs in flight
      if (callIdx === 2) {
        return new Promise<SessionPageResponse>((resolve) => {
          resolveStaleHead = resolve;
        });
      }
      // 3+: loadMore (old gateway ignores before, then growLimit returns all 65 rows)
      return Promise.resolve(legacyPage(all.slice(0, opts?.limit ?? SESSIONS_PAGE_SIZE)));
    });

    const { result } = renderHook(() => useSessionList(baseProps));
    await waitFor(() => expect(result.current.loading).toBe(false));

    // Start a slow head refresh, then click loadMore before it resolves.
    act(() => {
      void result.current.reload();
    });
    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.pagingFallback).toBe(true);
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 15);

    // Late resolution of the aborted head request must be ignored.
    await act(async () => {
      resolveStaleHead?.(legacyPage(all.slice(0, SESSIONS_PAGE_SIZE)));
    });
    expect(result.current.pagingFallback).toBe(true);
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 15);
  });

  it("filters client-side when the gateway ignores search", async () => {
    const data = rows(3);
    data[1] = { ...data[1], agentName: "support-bot" };
    vi.spyOn(api, "listSessionsPage").mockResolvedValue(legacyPage(data));
    const { result } = renderHook(() => useSessionList({ ...baseProps, search: "support" }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.visibleRows.map((r) => r.agentName)).toEqual(["support-bot"]);
  });

  it("drops a previous filter's late response", async () => {
    let resolveOld: ((v: SessionPageResponse) => void) | null = null;
    const fresh = rows(2, 100);
    vi.spyOn(api, "listSessionsPage").mockImplementation((_a, opts) =>
      opts?.status === "active"
        ? Promise.resolve(legacyPage(fresh))
        : new Promise<SessionPageResponse>((r) => {
            resolveOld = r;
          })
    );
    const { result, rerender } = renderHook((props) => useSessionList(props), {
      initialProps: baseProps
    });
    rerender({ ...baseProps, status: "active" });
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      resolveOld?.(legacyPage(rows(5)));
    });
    expect(result.current.rows.map((r) => r.sessionId)).toEqual(fresh.map((r) => r.sessionId));
  });

  it("an explicit reload re-reads every loaded row; background polls stay head-only", async () => {
    const all = rows(SESSIONS_PAGE_SIZE + 10);
    const spy = vi.spyOn(api, "listSessionsPage").mockImplementation(async (_a, opts) => {
      if (opts?.before) return legacyPage(all.slice(SESSIONS_PAGE_SIZE));
      return legacyPage(all.slice(0, opts?.limit ?? 100));
    });
    const { result } = renderHook(() => useSessionList(baseProps));
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 10);

    await act(async () => {
      await result.current.reload();
    });
    const last = spy.mock.calls[spy.mock.calls.length - 1][1];
    expect(last).toMatchObject({ limit: SESSIONS_PAGE_SIZE + 10 });
    expect(last?.before).toBeUndefined();
    expect(result.current.rows).toHaveLength(SESSIONS_PAGE_SIZE + 10);
    expect(result.current.hasMore).toBe(false);
  });

  it("hands a 401 to onUnauthorized", async () => {
    vi.spyOn(api, "listSessionsPage").mockRejectedValue(new Error("401: session expired"));
    const onUnauthorized = vi.fn<() => void>();
    const { result } = renderHook(() => useSessionList({ ...baseProps, onUnauthorized }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(onUnauthorized).toHaveBeenCalled();
  });
});
