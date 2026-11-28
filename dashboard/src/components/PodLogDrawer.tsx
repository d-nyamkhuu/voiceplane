import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  Copy,
  Download,
  Pause,
  Play,
  RefreshCw,
  Search,
  WrapText
} from "lucide-react";
import { api, formatApiError, type PodSummary } from "../api/client";
import { useCopyFeedback } from "../hooks/useCopyFeedback";
import { SlideOverDrawer } from "./ui";

export interface LogTarget {
  name: string;
  namespace: string;
  waitingReason?: string | null;
  waitingMessage?: string | null;
}

export function PodLogDrawer({
  target,
  pods,
  onClose
}: {
  target: LogTarget | null;
  pods?: PodSummary[];
  onClose: () => void;
}) {
  if (!target) return null;
  return (
    <PodLogDrawerBody
      key={`${target.namespace}/${target.name}`}
      target={target}
      pods={pods}
      onClose={onClose}
    />
  );
}

function PodLogDrawerBody({
  target,
  pods,
  onClose
}: {
  target: LogTarget;
  pods?: PodSummary[];
  onClose: () => void;
}) {
  const [rawText, setRawText] = useState("");
  const [loading, setLoading] = useState(true);
  const [tail, setTail] = useState(300);
  const [search, setSearch] = useState("");
  const [wrapLines, setWrapLines] = useState(true);
  const [follow, setFollow] = useState(false);
  const { copied, copy } = useCopyFeedback();
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const reqIdRef = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const targetName = target.name;
  const targetNamespace = target.namespace;
  const matchedPod = useMemo(
    () =>
      pods?.find((p) => p.name === targetName && p.namespace === targetNamespace) ?? null,
    [pods, targetName, targetNamespace]
  );
  const waitingReason = matchedPod?.waitingReason ?? target.waitingReason ?? null;
  const waitingMessage = matchedPod?.waitingMessage ?? target.waitingMessage ?? null;

  const fetchLogs = useCallback(
    async (silent = false) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      const reqId = ++reqIdRef.current;
      if (!silent) setLoading(true);
      try {
        const txt = await api.getPodLogs(targetName, tail, targetNamespace, controller.signal);
        if (reqId !== reqIdRef.current || controller.signal.aborted) return;
        setRawText(txt || "(no log output yet)");
      } catch (err) {
        if (
          reqId !== reqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setRawText(`Error fetching logs: ${formatApiError(err)}`);
      } finally {
        // Clear loading whenever the latest request finishes (even if a silent follow poll superseded a manual refresh).
        if (reqId === reqIdRef.current) setLoading(false);
      }
    },
    [targetName, targetNamespace, tail]
  );

  useEffect(() => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++reqIdRef.current;
    void api
      .getPodLogs(targetName, tail, targetNamespace, controller.signal)
      .then((txt) => {
        if (reqId !== reqIdRef.current || controller.signal.aborted) return;
        setRawText(txt || "(no log output yet)");
      })
      .catch((err) => {
        if (
          reqId !== reqIdRef.current ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setRawText(`Error fetching logs: ${formatApiError(err)}`);
      })
      .finally(() => {
        if (reqId === reqIdRef.current) setLoading(false);
      });
    return () => {
      controller.abort();
      reqIdRef.current += 1;
    };
  }, [targetName, targetNamespace, tail]);

  useEffect(() => {
    if (!follow) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const schedule = () => {
      if (cancelled) return;
      timer = setTimeout(async () => {
        if (cancelled) return;
        if (document.visibilityState === "visible") {
          await fetchLogs(true);
        }
        schedule();
      }, 3000);
    };
    schedule();
    return () => {
      cancelled = true;
      if (timer !== null) clearTimeout(timer);
    };
  }, [follow, fetchLogs]);

  useEffect(() => {
    if (follow && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [rawText, follow]);

  const lines = useMemo(() => {
    const all = rawText.split("\n");
    const q = search.trim().toLowerCase();
    if (!q) return all;
    return all.filter((line) => line.toLowerCase().includes(q));
  }, [rawText, search]);

  function handleDownload() {
    if (!target) return;
    const blob = new Blob([rawText], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${target.name}.log`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  return (
    <SlideOverDrawer
      open={Boolean(target)}
      title="Pod Logs"
      subtitle={target ? `${target.namespace} / ${target.name}` : undefined}
      widthClass="max-w-3xl"
      onClose={onClose}
      footer={
        target && (
          <div className="flex w-full flex-wrap items-center justify-between gap-2">
            <span className="font-mono text-xs text-slate-500 tabular-nums">
              {lines.length} line{lines.length === 1 ? "" : "s"}
              {search.trim() ? " matching filter" : ""}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => void copy(lines.join("\n"))}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                {copied ? (
                  <Check className="h-3.5 w-3.5 text-emerald-600" />
                ) : (
                  <Copy className="h-3.5 w-3.5" />
                )}
                {copied ? "Copied" : "Copy"}
              </button>
              <button
                type="button"
                onClick={handleDownload}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50"
              >
                <Download className="h-3.5 w-3.5" /> Download
              </button>
              <button
                type="button"
                onClick={() => void fetchLogs()}
                disabled={loading}
                className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
              >
                <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /> Refresh
              </button>
              <button
                type="button"
                onClick={onClose}
                className="rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700"
              >
                Close
              </button>
            </div>
          </div>
        )
      }
    >
      <div className="flex h-full min-h-[460px] flex-col gap-3">
        {waitingReason && (
          <div className="flex items-start gap-2.5 rounded-xl border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-900">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-600" />
            <div className="min-w-0 space-y-0.5">
              <div className="font-semibold text-rose-800">
                Container Waiting: <code className="font-mono">{waitingReason}</code>
              </div>
              {waitingMessage && (
                <div className="break-words font-mono text-[11px] text-rose-700">
                  {waitingMessage}
                </div>
              )}
            </div>
          </div>
        )}

        {/* Interactive Log Controls */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-[200px] flex-1">
            <Search className="pointer-events-none absolute top-1/2 left-3 h-3.5 w-3.5 -translate-y-1/2 text-slate-400" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Filter logs (e.g. ERROR, livekit, TTFB)..."
              className="w-full rounded-lg border border-slate-300 bg-white py-1.5 pr-3 pl-8 text-xs text-slate-900 placeholder:text-slate-400"
            />
          </div>
          <select
            value={tail}
            onChange={(e) => setTail(Number(e.target.value))}
            aria-label="Tail line count"
            className="rounded-lg border border-slate-300 bg-white py-1.5 pl-2.5 text-xs font-medium text-slate-700"
          >
            <option value={100}>Tail 100</option>
            <option value={300}>Tail 300</option>
            <option value={1000}>Tail 1000</option>
          </select>
          <button
            type="button"
            onClick={() => setWrapLines((w) => !w)}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
              wrapLines
                ? "border-indigo-300 bg-indigo-50 text-indigo-700"
                : "border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
            title="Toggle line wrap"
          >
            <WrapText className="h-3.5 w-3.5" /> Wrap
          </button>
          <button
            type="button"
            onClick={() => setFollow((f) => !f)}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-xs font-medium transition ${
              follow
                ? "border-emerald-300 bg-emerald-50 text-emerald-700"
                : "border-slate-300 bg-white text-slate-700 hover:bg-slate-50"
            }`}
            title="Auto-refresh every 3 seconds"
          >
            {follow ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
            {follow ? "Following" : "Follow"}
          </button>
        </div>

        {/* Highlighted Log Output */}
        <div
          ref={scrollRef}
          className="flex-1 overflow-auto rounded-xl border border-slate-800 bg-slate-950 p-3.5 font-mono text-xs leading-relaxed text-slate-200"
        >
          {loading && !rawText ? (
            <div className="text-slate-400">Loading pod logs...</div>
          ) : lines.length === 0 ? (
            <div className="text-slate-400">No log lines match &ldquo;{search}&rdquo;.</div>
          ) : (
            <div className="space-y-0.5">
              {lines.map((line, i) => {
                const isError = /\b(ERROR|CRITICAL|FATAL|Traceback|Exception)\b/i.test(line);
                const isWarn = !isError && /\b(WARN|WARNING)\b/i.test(line);
                const isInfo = !isError && !isWarn && /\bINFO\b/.test(line);
                const cls = isError
                  ? "bg-rose-950/50 text-rose-300"
                  : isWarn
                    ? "bg-amber-950/40 text-amber-200"
                    : isInfo
                      ? "text-slate-200"
                      : "text-slate-300";
                return (
                  <div
                    key={i}
                    className={`flex gap-3 rounded px-1.5 py-0.5 ${cls} ${
                      wrapLines ? "whitespace-pre-wrap break-all" : "whitespace-pre"
                    }`}
                  >
                    <span className="w-7 shrink-0 select-none text-right text-[11px] text-slate-600 tabular-nums">
                      {i + 1}
                    </span>
                    <span className="min-w-0 flex-1">{line || " "}</span>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </SlideOverDrawer>
  );
}
