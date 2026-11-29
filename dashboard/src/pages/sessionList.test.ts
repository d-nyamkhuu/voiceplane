import { describe, expect, it } from "vitest";
import type { SessionRecord } from "../api/client";
import {
  appendPage,
  cursorWasIgnored,
  matchesSessionFilter,
  mergeHeadPage,
  parseServerTimestampMs,
  sessionCursor
} from "./sessionList";

function row(id: string, startedAt: string, extra: Partial<SessionRecord> = {}): SessionRecord {
  return {
    sessionId: id,
    agentName: "bot",
    namespace: "ns",
    podName: `pod-${id}`,
    revision: "r1",
    transport: "livekit",
    status: "completed",
    startedAt,
    metadata: {},
    ...extra
  };
}

describe("parseServerTimestampMs / sessionCursor", () => {
  it("treats naive timestamps as UTC", () => {
    expect(parseServerTimestampMs("2026-11-27T10:00:00.123456")).toBe(
      Date.UTC(2026, 10, 27, 10, 0, 0, 123)
    );
    expect(parseServerTimestampMs("2026-11-27T10:00:00+00:00")).toBe(
      Date.UTC(2026, 10, 27, 10, 0, 0)
    );
    expect(parseServerTimestampMs("2026-11-27T10:00:00Z")).toBe(Date.UTC(2026, 10, 27, 10));
  });

  it("builds <startedAtMs>:<sessionId>", () => {
    const r = row("abc", "2026-11-27T10:00:00Z");
    expect(sessionCursor(r)).toBe(`${Date.UTC(2026, 10, 27, 10)}:abc`);
  });
});

describe("matchesSessionFilter", () => {
  const r = row("sess-42", "2026-11-27T10:00:00Z", { agentName: "Support", status: "active" });
  it("filters by status and id/agent/pod substring", () => {
    expect(matchesSessionFilter(r, "all", "")).toBe(true);
    expect(matchesSessionFilter(r, "active", "support")).toBe(true);
    expect(matchesSessionFilter(r, "completed", "")).toBe(false);
    expect(matchesSessionFilter(r, "all", "pod-sess")).toBe(true);
    expect(matchesSessionFilter(r, "all", "nope")).toBe(false);
  });
});

describe("mergeHeadPage", () => {
  const a = row("a", "2026-11-27T10:00:05Z");
  const b = row("b", "2026-11-27T10:00:04Z");
  const c = row("c", "2026-11-27T10:00:03Z");
  const d = row("d", "2026-11-27T10:00:02Z");

  it("keeps loaded rows older than the refreshed head", () => {
    const merged = mergeHeadPage([b, c, d], [a, b], 2);
    expect(merged.map((r) => r.sessionId)).toEqual(["a", "b", "c", "d"]);
  });

  it("a short head is the whole result set", () => {
    expect(mergeHeadPage([a, b, c, d], [a], 2).map((r) => r.sessionId)).toEqual(["a"]);
  });

  it("drops rows that moved into the head range", () => {
    const bActive = { ...b, status: "active" as const };
    const merged = mergeHeadPage([a, b, c], [bActive, c], 2);
    expect(merged.map((r) => r.sessionId)).toEqual(["b", "c"]);
    expect(merged[0].status).toBe("active");
  });
});

describe("appendPage / cursorWasIgnored", () => {
  const a = row("a", "2026-11-27T10:00:05Z");
  const b = row("b", "2026-11-27T10:00:04Z");
  const c = row("c", "2026-11-27T10:00:03Z");

  it("appends without duplicates", () => {
    expect(appendPage([a, b], [b, c]).map((r) => r.sessionId)).toEqual(["a", "b", "c"]);
  });

  it("detects a gateway that ignored before=", () => {
    const cursor = sessionCursor(b);
    const seen = new Set(["a", "b"]);
    // Old gateway: the same head page comes back.
    expect(cursorWasIgnored([a, b], cursor, seen)).toBe(true);
    // Old gateway with a brand-new call on top: still newer than the cursor.
    expect(cursorWasIgnored([row("z", "2026-11-27T10:00:09Z"), a], cursor, seen)).toBe(true);
    // New gateway: only older rows.
    expect(cursorWasIgnored([c], cursor, seen)).toBe(false);
    expect(cursorWasIgnored([], cursor, seen)).toBe(false);
  });

  it("does not treat a same-ms cursor-row echo at a page boundary as an ignored cursor", () => {
    const withMicros = row("b", "2026-11-27T10:00:04.123456Z");
    const cursor = sessionCursor(withMicros);
    const seen = new Set(["a", "b"]);
    // Gateway widened before= by +999us and echoed only the cursor row at the end of the dataset.
    expect(cursorWasIgnored([withMicros], cursor, seen)).toBe(false);
    // Echoed cursor row plus an older row is also valid.
    expect(cursorWasIgnored([withMicros, c], cursor, seen)).toBe(false);
    // Same-ms non-cursor seen row still indicates an ignored cursor.
    const sameMsEarlier = row("a", "2026-11-27T10:00:04.123900Z");
    expect(cursorWasIgnored([sameMsEarlier, withMicros], cursor, seen)).toBe(true);
  });
});
