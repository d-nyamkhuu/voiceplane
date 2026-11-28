import { act, renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { api, type SessionRecord } from "../api/client";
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
    const spy = vi.spyOn(api, "listSessions").mockResolvedValue([]);
    renderHook(() => useSessionList({ ...baseProps, status: "active", search: " sess " }));
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(spy.mock.calls[0][1]).toMatchObject({
      status: "active",
      search: "sess",
      limit: SESSIONS_PAGE_SIZE
    });
    expect(spy.mock.calls[0][1]?.before).toBeUndefined();
  });

  it("omits status for 'all' and pages with before=", async () => {
    const page1 = rows(SESSIONS_PAGE_SIZE);
    const page2 = rows(10, SESSIONS_PAGE_SIZE);
    const spy = vi
      .spyOn(api, "listSessions")
      .mockResolvedValueOnce(page1)
      .mockResolvedValueOnce(page2);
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

  it("falls back to a growing limit when an older gateway ignores before=", async () => {
    const all = rows(SESSIONS_PAGE_SIZE + 20);
    const spy = vi.spyOn(api, "listSessions").mockImplementation(async (_agent, opts) =>
      // Old gateway: ignores `before` and `search`, honours `limit`.
      all.slice(0, opts?.limit ?? 100)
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

  it("filters client-side when the gateway ignores search", async () => {
    const data = rows(3);
    data[1] = { ...data[1], agentName: "support-bot" };
    vi.spyOn(api, "listSessions").mockResolvedValue(data);
    const { result } = renderHook(() => useSessionList({ ...baseProps, search: "support" }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.visibleRows.map((r) => r.agentName)).toEqual(["support-bot"]);
  });

  it("drops a previous filter's late response", async () => {
    let resolveOld: ((v: SessionRecord[]) => void) | null = null;
    const fresh = rows(2, 100);
    vi.spyOn(api, "listSessions").mockImplementation((_a, opts) =>
      opts?.status === "active"
        ? Promise.resolve(fresh)
        : new Promise<SessionRecord[]>((r) => {
            resolveOld = r;
          })
    );
    const { result, rerender } = renderHook((props) => useSessionList(props), {
      initialProps: baseProps
    });
    rerender({ ...baseProps, status: "active" });
    await waitFor(() => expect(result.current.loading).toBe(false));
    await act(async () => {
      resolveOld?.(rows(5));
    });
    expect(result.current.rows.map((r) => r.sessionId)).toEqual(fresh.map((r) => r.sessionId));
  });

  it("an explicit reload re-reads every loaded row; background polls stay head-only", async () => {
    const all = rows(SESSIONS_PAGE_SIZE + 10);
    const spy = vi.spyOn(api, "listSessions").mockImplementation(async (_a, opts) => {
      if (opts?.before) return all.slice(SESSIONS_PAGE_SIZE);
      return all.slice(0, opts?.limit ?? 100);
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
    vi.spyOn(api, "listSessions").mockRejectedValue(new Error("401: session expired"));
    const onUnauthorized = vi.fn<() => void>();
    const { result } = renderHook(() => useSessionList({ ...baseProps, onUnauthorized }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(onUnauthorized).toHaveBeenCalled();
  });
});
