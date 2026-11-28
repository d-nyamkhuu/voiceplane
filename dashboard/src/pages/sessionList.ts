import type { SessionRecord } from "../api/client";

/**
 * Pure helpers for the server-paged Sessions list. The gateway orders
 * `GET /v1/sessions` by `startedAt` descending (session id as tie-break).
 * Newer gateways return an exact microsecond cursor in `X-Next-Cursor` and
 * accept `?cursor=`; older gateways page with `?before=<startedAtMs>:<sessionId>`.
 */

const HAS_TZ = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;

/** Epoch ms for a gateway timestamp. A naive ISO string (SQLite) is UTC, not local time. */
export function parseServerTimestampMs(iso: string): number {
  const ms = Date.parse(HAS_TZ.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(ms) ? 0 : ms;
}

/** Legacy millisecond keyset cursor for the page after `row`. */
export function sessionCursor(row: SessionRecord): string {
  return `${parseServerTimestampMs(row.startedAt)}:${row.sessionId}`;
}

function parseLegacyCursor(cursor: string): { ms: number; sessionId: string } {
  const sep = cursor.indexOf(":");
  if (sep < 0) return { ms: Number(cursor), sessionId: "" };
  return {
    ms: Number(cursor.slice(0, sep)),
    sessionId: cursor.slice(sep + 1)
  };
}

/** True when `row` sorts strictly after `ref` in (startedAt desc, sessionId desc) order. */
function isOlderThan(row: SessionRecord, ref: SessionRecord): boolean {
  const a = parseServerTimestampMs(row.startedAt);
  const b = parseServerTimestampMs(ref.startedAt);
  return a < b || (a === b && row.sessionId < ref.sessionId);
}

/**
 * Same filter the server applies (status, and substring of session id / agent /
 * pod). Applied to every response as well, so an older gateway that ignores
 * `search` still shows only matching rows.
 */
export function matchesSessionFilter(row: SessionRecord, status: string, search: string): boolean {
  if (status !== "all" && row.status !== status) return false;
  const q = search.trim().toLowerCase();
  if (!q) return true;
  return (
    row.sessionId.toLowerCase().includes(q) ||
    row.agentName.toLowerCase().includes(q) ||
    row.podName.toLowerCase().includes(q)
  );
}

/**
 * Merge a refreshed first page into the loaded list: the head replaces the
 * newest rows, and rows loaded by "load more" that are strictly older than the
 * head's last row are kept. A short head (fewer than `limit` rows) is the
 * whole result set, so nothing older survives (e.g. calls that ended drop out
 * of an "active" view).
 */
export function mergeHeadPage(
  prev: SessionRecord[],
  head: SessionRecord[],
  limit: number
): SessionRecord[] {
  if (head.length < limit || head.length === 0) return head;
  const last = head[head.length - 1];
  const ids = new Set(head.map((r) => r.sessionId));
  const older = prev.filter((r) => !ids.has(r.sessionId) && isOlderThan(r, last));
  return older.length > 0 ? [...head, ...older] : head;
}

/** Append a "load more" page, skipping rows already shown. */
export function appendPage(prev: SessionRecord[], page: SessionRecord[]): SessionRecord[] {
  const ids = new Set(prev.map((r) => r.sessionId));
  const fresh = page.filter((r) => !ids.has(r.sessionId));
  return fresh.length > 0 ? [...prev, ...fresh] : prev;
}

/**
 * Whether the gateway ignored `before` (older gateways return the first page
 * again). A cursor that was applied never yields rows newer than it. Gateways
 * that widen millisecond `before=` cursors by +999µs echo the cursor row itself
 * at an exact page boundary, so a same-ms echo of the cursor row alone is NOT
 * treated as an ignored cursor.
 */
export function cursorWasIgnored(
  page: SessionRecord[],
  cursor: string,
  seenIds: ReadonlySet<string>
): boolean {
  if (page.length === 0) return false;
  const { ms, sessionId: cursorId } = parseLegacyCursor(cursor);
  if (page.some((r) => parseServerTimestampMs(r.startedAt) > ms)) {
    return true;
  }
  const withoutCursorEcho = page.filter(
    (r) => !(r.sessionId === cursorId && parseServerTimestampMs(r.startedAt) === ms)
  );
  return withoutCursorEcho.length > 0 && withoutCursorEcho.every((r) => seenIds.has(r.sessionId));
}
