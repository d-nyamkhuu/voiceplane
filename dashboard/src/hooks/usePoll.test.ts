import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ALL_ORGS_POLL_MS,
  IDLE_AFTER_MS,
  MAX_IDLE_POLL_MS,
  POLL_BASE_MS,
  basePollIntervalMs,
  computePollDelay,
  markUserActivity,
  usePoll
} from "./usePoll";

describe("computePollDelay", () => {
  it("uses the base interval while the user is active", () => {
    expect(computePollDelay(POLL_BASE_MS, 0)).toBe(POLL_BASE_MS);
    expect(computePollDelay(POLL_BASE_MS, IDLE_AFTER_MS - 1)).toBe(POLL_BASE_MS);
  });

  it("doubles per idle minute and caps", () => {
    expect(computePollDelay(POLL_BASE_MS, IDLE_AFTER_MS)).toBe(8000);
    expect(computePollDelay(POLL_BASE_MS, 2 * IDLE_AFTER_MS)).toBe(16_000);
    expect(computePollDelay(POLL_BASE_MS, 30 * IDLE_AFTER_MS)).toBe(MAX_IDLE_POLL_MS);
  });

  it("never goes below the base interval", () => {
    expect(computePollDelay(ALL_ORGS_POLL_MS, 0)).toBe(ALL_ORGS_POLL_MS);
    expect(computePollDelay(90_000, 10 * IDLE_AFTER_MS)).toBe(90_000);
  });

  it("slows the All Organizations view to 30s", () => {
    expect(basePollIntervalMs("*")).toBe(30_000);
    expect(basePollIntervalMs("tenant-a")).toBe(POLL_BASE_MS);
  });
});

describe("usePoll", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    markUserActivity(Date.now());
  });
  afterEach(() => {
    vi.useRealTimers();
    Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
  });

  it("never overlaps: the next tick waits for the previous task to settle", async () => {
    let resolveTask: (() => void) | null = null;
    const task = vi.fn<() => Promise<void>>(
      () =>
        new Promise<void>((resolve) => {
          resolveTask = resolve;
        })
    );
    renderHook(() => usePoll(task, { baseMs: 1000, enabled: true }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(task).toHaveBeenCalledTimes(1);
    // Still in flight: no matter how long, no second call.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(task).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveTask?.();
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(task).toHaveBeenCalledTimes(2);
  });

  it("skips ticks while the document is hidden", async () => {
    const task = vi.fn<() => Promise<void>>(async () => {});
    Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
    renderHook(() => usePoll(task, { baseMs: 1000, enabled: true }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(task).not.toHaveBeenCalled();
  });

  it("does nothing while disabled (paused)", async () => {
    const task = vi.fn<() => Promise<void>>(async () => {});
    renderHook(() => usePoll(task, { baseMs: 1000, enabled: false }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(task).not.toHaveBeenCalled();
  });

  it("backs off while idle and catches up on activity", async () => {
    const task = vi.fn<() => Promise<void>>(async () => {});
    renderHook(() => usePoll(task, { baseMs: 1000, enabled: true }));

    // Idle for several minutes: ticks space out to the 60s cap.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(7 * IDLE_AFTER_MS);
    });
    const afterIdle = task.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(task.mock.calls.length - afterIdle).toBeLessThanOrEqual(1);

    // Activity wakes the poller (data is older than baseMs, so it runs right away).
    const beforeWake = task.mock.calls.length;
    await act(async () => {
      markUserActivity(Date.now());
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(task.mock.calls.length).toBe(beforeWake + 1);
  });
});
