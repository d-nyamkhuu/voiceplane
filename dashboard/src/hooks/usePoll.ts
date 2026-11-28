import { useEffect, useRef } from "react";

/** Poll period while the user is active on a single-organization view. */
export const POLL_BASE_MS = 4000;
/** The "All Organizations" ("*") view fans out across every tenant, so it polls far less often. */
export const ALL_ORGS_POLL_MS = 30_000;
/** No pointer/keyboard input for this long counts as idle and starts the back-off. */
export const IDLE_AFTER_MS = 60_000;
/** Longest gap between polls while idle. */
export const MAX_IDLE_POLL_MS = 60_000;

export function basePollIntervalMs(activeNs: string): number {
  return activeNs === "*" ? ALL_ORGS_POLL_MS : POLL_BASE_MS;
}

/**
 * Delay before the next poll. Active users get `baseMs`; after `IDLE_AFTER_MS`
 * without input the delay doubles for every further idle minute, capped at
 * `MAX_IDLE_POLL_MS` (never below `baseMs`).
 */
export function computePollDelay(baseMs: number, idleForMs: number): number {
  if (idleForMs < IDLE_AFTER_MS) return baseMs;
  const steps = Math.floor(idleForMs / IDLE_AFTER_MS);
  return Math.max(baseMs, Math.min(MAX_IDLE_POLL_MS, baseMs * 2 ** steps));
}

// ---- Shared user-activity tracker (one set of listeners for every poller) ----

let lastActivityAt = Date.now();
let trackingInstalled = false;
const wakeListeners = new Set<() => void>();

/** Record user activity; pollers that backed off are woken so the view catches up quickly. */
export function markUserActivity(now = Date.now()): void {
  const wasIdle = now - lastActivityAt >= IDLE_AFTER_MS;
  lastActivityAt = now;
  if (wasIdle) wakeListeners.forEach((fn) => fn());
}

export function idleForMs(now = Date.now()): number {
  return Math.max(0, now - lastActivityAt);
}

function installActivityTracking(): void {
  if (trackingInstalled || typeof window === "undefined") return;
  trackingInstalled = true;
  const onActivity = () => markUserActivity();
  for (const ev of ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"]) {
    window.addEventListener(ev, onActivity, { passive: true, capture: true });
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    lastActivityAt = Date.now();
    // Coming back to the tab always wakes pollers (they skipped ticks while hidden).
    wakeListeners.forEach((fn) => fn());
  });
}

/**
 * Non-overlapping chained-timeout poll.
 *
 * - The next tick is scheduled only after the previous `task` settles.
 * - Ticks are skipped while the document is hidden.
 * - The delay backs off while the user is idle (see `computePollDelay`) and
 *   snaps back (running soon if the data is older than `baseMs`) on activity
 *   or when the tab becomes visible again.
 * - `task` is read through a ref; it does not restart the loop. The caller does
 *   its own initial fetch; the first tick runs after one interval.
 */
export function usePoll(
  task: () => Promise<unknown> | void,
  { baseMs, enabled }: { baseMs: number; enabled: boolean }
): void {
  const taskRef = useRef(task);
  useEffect(() => {
    taskRef.current = task;
  });

  useEffect(() => {
    if (!enabled) return;
    installActivityTracking();
    let cancelled = false;
    let running = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let nextAt = 0;
    let lastRunAt = Date.now();

    const schedule = (delay: number) => {
      if (cancelled) return;
      if (timer !== null) clearTimeout(timer);
      nextAt = Date.now() + delay;
      timer = setTimeout(() => void tick(), delay);
    };

    const tick = async () => {
      timer = null;
      if (cancelled) return;
      if (document.visibilityState === "visible") {
        running = true;
        try {
          await taskRef.current();
        } catch {
          // The task owns its error reporting; the loop keeps going.
        } finally {
          running = false;
        }
        lastRunAt = Date.now();
      }
      if (cancelled) return;
      schedule(computePollDelay(baseMs, idleForMs()));
    };

    const wake = () => {
      // In flight: the post-run schedule already uses the (now active) base delay.
      if (cancelled || running || timer === null) return;
      const due = Math.max(0, baseMs - (Date.now() - lastRunAt));
      if (Date.now() + due < nextAt) schedule(due);
    };

    wakeListeners.add(wake);
    schedule(computePollDelay(baseMs, idleForMs()));
    return () => {
      cancelled = true;
      wakeListeners.delete(wake);
      if (timer !== null) clearTimeout(timer);
    };
  }, [baseMs, enabled]);
}
