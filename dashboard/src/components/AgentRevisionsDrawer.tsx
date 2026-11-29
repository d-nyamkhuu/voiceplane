import { useCallback, useEffect, useRef, useState } from "react";
import {
  ArrowUpRight,
  Code2,
  Container,
  GitBranch,
  History,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Split,
  XCircle
} from "lucide-react";
import {
  api,
  formatApiError,
  type AgentResponse,
  type AgentRevisionRecord,
  type CanaryStatusResponse
} from "../api/client";
import { BOT_TEMPLATES } from "../pages/botTemplates";
import { useToast } from "./Toast";
import { CodeEditor, ConfirmDialog, SlideOverDrawer, formatShortDateTime } from "./ui";

interface Props {
  agent: AgentResponse | null;
  canOperate: boolean;
  onClose: () => void;
  onChanged: () => void;
}

const WEIGHT_PRESETS = [0, 10, 25, 50, 100];

export function AgentRevisionsDrawer(props: Props) {
  if (!props.agent) return null;
  return (
    <AgentRevisionsDrawerBody
      key={`${props.agent.namespace}/${props.agent.name}`}
      agent={props.agent}
      canOperate={props.canOperate}
      onClose={props.onClose}
      onChanged={props.onChanged}
    />
  );
}

function AgentRevisionsDrawerBody({
  agent,
  canOperate,
  onClose,
  onChanged
}: Omit<Props, "agent"> & { agent: AgentResponse }) {
  const toast = useToast();
  const isInitialCodeAgent = Boolean(agent.spec.codeConfigMap);
  const [revisions, setRevisions] = useState<AgentRevisionRecord[]>([]);
  const [canary, setCanary] = useState<CanaryStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Canary mode: select existing revision vs stage brand-new canary directly
  const [canaryMode, setCanaryMode] = useState<"existing" | "new">("existing");
  const [targetRevision, setTargetRevision] = useState("");
  const [weight, setWeight] = useState(10);
  const [canaryNote, setCanaryNote] = useState("");

  // New canary staging fields
  const [newSource, setNewSource] = useState<"code" | "image">(
    isInitialCodeAgent ? "code" : "image"
  );
  const [newImage, setNewImage] = useState(agent.spec.image);
  const [newBotCode, setNewBotCode] = useState(isInitialCodeAgent ? "" : BOT_TEMPLATES[0].code);
  const [newCodeLoading, setNewCodeLoading] = useState(isInitialCodeAgent);
  const [newCodeError, setNewCodeError] = useState<string | null>(null);

  // Confirmations
  const [rollbackTarget, setRollbackTarget] = useState<AgentRevisionRecord | null>(null);
  const [confirmPromote, setConfirmPromote] = useState(false);
  const [confirmAbort, setConfirmAbort] = useState(false);

  const agentName = agent.name;
  const agentNamespace = agent.namespace;
  const loadReqIdRef = useRef(0);
  const loadAbortRef = useRef<AbortController | null>(null);

  const applyRevisionData = useCallback(
    (revs: AgentRevisionRecord[], canaryStatus: CanaryStatusResponse) => {
      setRevisions(revs);
      setCanary(canaryStatus);
      const firstOther = revs.find((r) => !r.isCurrent);
      if (canaryStatus.active && canaryStatus.canaryRevision) {
        setTargetRevision(canaryStatus.canaryRevision);
        setWeight(canaryStatus.weight);
        setCanaryNote(canaryStatus.canaryNote || "");
        setCanaryMode("existing");
      } else {
        setTargetRevision(firstOther?.revision || "");
        setWeight(10);
        setCanaryNote("");
        if (!firstOther) setCanaryMode("new");
      }
    },
    []
  );

  const load = useCallback(async () => {
    loadAbortRef.current?.abort();
    const controller = new AbortController();
    loadAbortRef.current = controller;
    const reqId = ++loadReqIdRef.current;
    setLoading(true);
    setError(null);
    try {
      const [revs, canaryStatus] = await Promise.all([
        api.listAgentRevisions(agentName, agentNamespace, controller.signal),
        api.getAgentCanary(agentName, agentNamespace, controller.signal)
      ]);
      if (reqId !== loadReqIdRef.current || controller.signal.aborted) return;
      applyRevisionData(revs, canaryStatus);
    } catch (err) {
      if (
        reqId !== loadReqIdRef.current ||
        controller.signal.aborted ||
        (err instanceof DOMException && err.name === "AbortError")
      ) {
        return;
      }
      setError(formatApiError(err));
    } finally {
      if (reqId === loadReqIdRef.current) setLoading(false);
    }
  }, [agentName, agentNamespace, applyRevisionData]);

  useEffect(() => {
    const codeController = new AbortController();
    if (isInitialCodeAgent) {
      api
        .getAgentCode(agentName, agentNamespace, codeController.signal)
        .then((res) => {
          if (!codeController.signal.aborted) {
            setNewBotCode(res.code);
            setNewCodeError(null);
          }
        })
        .catch((err) => {
          if (
            codeController.signal.aborted ||
            (err instanceof DOMException && err.name === "AbortError")
          ) {
            return;
          }
          setNewBotCode("");
          setNewCodeError(
            `Failed to load current bot.py (${formatApiError(err)}). Reload, edit code, or select a template before staging a code canary.`
          );
        })
        .finally(() => {
          if (!codeController.signal.aborted) setNewCodeLoading(false);
        });
    }

    loadAbortRef.current?.abort();
    const listController = new AbortController();
    loadAbortRef.current = listController;
    const reqId = ++loadReqIdRef.current;
    void Promise.all([
      api.listAgentRevisions(agentName, agentNamespace, listController.signal),
      api.getAgentCanary(agentName, agentNamespace, listController.signal)
    ])
      .then(([revs, canaryStatus]) => {
        if (reqId !== loadReqIdRef.current || listController.signal.aborted) return;
        applyRevisionData(revs, canaryStatus);
        setError(null);
      })
      .catch((err) => {
        if (
          reqId !== loadReqIdRef.current ||
          listController.signal.aborted ||
          (err instanceof DOMException && err.name === "AbortError")
        ) {
          return;
        }
        setError(formatApiError(err));
      })
      .finally(() => {
        if (reqId === loadReqIdRef.current) setLoading(false);
      });

    return () => {
      codeController.abort();
      listController.abort();
      loadReqIdRef.current += 1;
    };
  }, [agentName, agentNamespace, isInitialCodeAgent, applyRevisionData]);

  async function applyCanary() {
    if (!agent) return;
    if (canaryMode === "existing") {
      if (weight > 0 && !targetRevision) {
        setError("Select a non-current revision or switch to 'Deploy New Canary'.");
        return;
      }
      setBusy(true);
      setError(null);
      try {
        await api.updateAgentCanary(
          agent.name,
          {
            weight,
            revision: weight > 0 ? targetRevision : null,
            note: canaryNote.trim()
          },
          agent.namespace
        );
        toast.success(
          weight === 0 ? "Canary traffic aborted" : `Canary traffic set to ${weight}%`,
          weight === 0
            ? `${agent.name} is serving 100% stable traffic.`
            : `Routing ${weight}% of new sessions to rev-${targetRevision.slice(0, 7)}.`
        );
        onChanged();
        await load();
      } catch (err) {
        setError(formatApiError(err));
      } finally {
        setBusy(false);
      }
      return;
    }

    // Deploy New Canary directly without touching 100% stable first
    const effectiveWeight = weight > 0 ? weight : 10;
    if (newSource === "image" && !newImage.trim()) {
      setError("Container Image is required to stage a new canary.");
      return;
    }
    if (newSource === "code" && newCodeError) {
      setError(newCodeError);
      return;
    }
    if (newSource === "code" && !newBotCode.trim()) {
      setError("bot.py source code is required to stage a new canary.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await api.updateAgentCanary(
        agent.name,
        {
          weight: effectiveWeight,
          spec: {
            ...agent.spec,
            canary: null,
            image: newImage.trim() || agent.spec.image,
            ...(newSource === "image" ? { codeConfigMap: null, codeSha256: null } : {})
          },
          botCode: newSource === "code" ? newBotCode : null,
          note: canaryNote.trim() || `Staged new canary at ${effectiveWeight}%`
        },
        agent.namespace
      );
      toast.success(
        `Staged new canary at ${effectiveWeight}%`,
        `Routing ${effectiveWeight}% of new calls to canary${
          updated.canaryRevision ? ` rev-${updated.canaryRevision.slice(0, 7)}` : ""
        }.`
      );
      onChanged();
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handlePromote() {
    if (!agent) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await api.promoteAgentCanary(agent.name, agent.namespace);
      setConfirmPromote(false);
      toast.success(
        `Promoted canary to 100% stable`,
        `${agent.name} is now running rev-${updated.revision.slice(0, 7)}.`
      );
      onChanged();
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleAbort() {
    if (!agent) return;
    setBusy(true);
    setError(null);
    try {
      await api.updateAgentCanary(agent.name, { weight: 0 }, agent.namespace);
      setConfirmAbort(false);
      toast.success("Canary rollout aborted", "All new sessions route to the stable revision.");
      onChanged();
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function handleRollback() {
    if (!agent || !rollbackTarget) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await api.rollbackAgent(
        agent.name,
        rollbackTarget.id,
        `Rolled back to #${rollbackTarget.revisionNumber} (${rollbackTarget.revision})`,
        agent.namespace
      );
      setRollbackTarget(null);
      toast.success(
        `Rolled back '${agent.name}'`,
        `Restored rev #${rollbackTarget.revisionNumber} (rev-${updated.revision.slice(0, 7)}).`
      );
      onChanged();
      await load();
    } catch (err) {
      setError(formatApiError(err));
    } finally {
      setBusy(false);
    }
  }

  const candidateRevs = revisions.filter((r) => !r.isCurrent);
  const stableWeight = canary?.active ? 100 - canary.weight : 100;
  const activeCanaryWeight = canary?.active ? canary.weight : 0;

  return (
    <>
      <SlideOverDrawer
        open={Boolean(agent)}
        title={agent ? `Revisions & Canary · ${agent.name}` : "Revisions & Canary"}
        subtitle={
          agent
            ? `Namespace ${agent.namespace} · Stable rev-${agent.revision.slice(0, 7)}`
            : undefined
        }
        widthClass="max-w-2xl"
        onClose={onClose}
      >
        <div className="space-y-6">
          {error && (
            <div className="rounded-lg border border-rose-200 bg-rose-50 px-3.5 py-2.5 text-xs text-rose-700">
              {error}
            </div>
          )}

          {/* Canary Traffic Split Section */}
          <section className="space-y-4 rounded-xl border border-slate-200 bg-slate-50/70 p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-amber-100 text-amber-700">
                  <Split className="h-4 w-4" />
                </div>
                <div>
                  <h3 className="text-xs font-semibold text-slate-900">Canary Traffic Split</h3>
                  <p className="text-[11px] text-slate-500">
                    Gradually shift new sessions between stable and canary revisions with warm pools
                    on both tracks.
                  </p>
                </div>
              </div>
              {canary?.active ? (
                <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2.5 py-0.5 text-[11px] font-semibold text-amber-800">
                  Active · {canary.weight}% Canary
                </span>
              ) : (
                <span className="inline-flex items-center rounded-full bg-slate-200/80 px-2.5 py-0.5 text-[11px] font-medium text-slate-600">
                  100% Stable
                </span>
              )}
            </div>

            {/* Visual Split Bar */}
            <div>
              <div className="mb-1.5 flex items-center justify-between text-[11px] font-medium tabular-nums">
                <span className="text-indigo-700">
                  Stable rev-{(canary?.stableRevision || agent?.revision || "").slice(0, 7)} (
                  {stableWeight}%)
                </span>
                {canary?.active && canary.canaryRevision ? (
                  <span className="text-amber-700">
                    Canary rev-{canary.canaryRevision.slice(0, 7)} ({activeCanaryWeight}%)
                  </span>
                ) : (
                  <span className="text-slate-400">Canary (0%)</span>
                )}
              </div>
              <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-slate-200">
                <div
                  className="bg-indigo-600 transition-all"
                  style={{ width: `${stableWeight}%` }}
                />
                {activeCanaryWeight > 0 && (
                  <div
                    className="bg-amber-500 transition-all"
                    style={{ width: `${activeCanaryWeight}%` }}
                  />
                )}
              </div>
            </div>

            {/* Side-by-side Stable vs Canary Telemetry */}
            {canary?.active && (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="rounded-lg border border-indigo-200/70 bg-white p-3">
                  <div className="text-[11px] font-semibold text-indigo-700 uppercase">
                    Stable · rev-{canary.stableRevision.slice(0, 7)}
                  </div>
                  <div className="mt-2 grid grid-cols-3 gap-2 text-xs tabular-nums">
                    <div>
                      <div className="text-[10px] text-slate-500">Sessions</div>
                      <div className="font-semibold text-slate-900">
                        {canary.stableMetrics.totalSessions}
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-slate-500">Error Rate</div>
                      <div className="font-semibold text-slate-900">
                        {canary.stableMetrics.errorRate.toFixed(1)}%
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-slate-500">Avg TTFB</div>
                      <div className="font-semibold text-slate-900">
                        {canary.stableMetrics.avgTtfbMs != null
                          ? `${Math.round(canary.stableMetrics.avgTtfbMs)}ms`
                          : "—"}
                      </div>
                    </div>
                  </div>
                </div>
                <div className="rounded-lg border border-amber-200 bg-white p-3">
                  <div className="text-[11px] font-semibold text-amber-700 uppercase">
                    Canary · rev-{(canary.canaryRevision || "").slice(0, 7)}
                  </div>
                  <div className="mt-2 grid grid-cols-3 gap-2 text-xs tabular-nums">
                    <div>
                      <div className="text-[10px] text-slate-500">Sessions</div>
                      <div className="font-semibold text-slate-900">
                        {canary.canaryMetrics.totalSessions}
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-slate-500">Error Rate</div>
                      <div
                        className={`font-semibold ${
                          canary.canaryMetrics.errorRate > canary.stableMetrics.errorRate
                            ? "text-rose-600"
                            : "text-emerald-700"
                        }`}
                      >
                        {canary.canaryMetrics.errorRate.toFixed(1)}%
                      </div>
                    </div>
                    <div>
                      <div className="text-[10px] text-slate-500">Avg TTFB</div>
                      <div className="font-semibold text-slate-900">
                        {canary.canaryMetrics.avgTtfbMs != null
                          ? `${Math.round(canary.canaryMetrics.avgTtfbMs)}ms`
                          : "—"}
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Interactive Controls */}
            {canOperate && (
              <div className="space-y-3 border-t border-slate-200/80 pt-3">
                {/* Mode Toggle: Select Existing Revision vs Deploy New Canary */}
                <div className="grid grid-cols-2 rounded-lg border border-slate-200 bg-white p-1 text-xs">
                  <button
                    type="button"
                    onClick={() => setCanaryMode("existing")}
                    className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 font-semibold transition ${
                      canaryMode === "existing"
                        ? "bg-slate-900 text-white shadow-2xs"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    <GitBranch className="h-3.5 w-3.5" /> Select Existing Revision
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setCanaryMode("new");
                      if (weight === 0) setWeight(10);
                    }}
                    className={`inline-flex items-center justify-center gap-1.5 rounded-md px-2.5 py-1.5 font-semibold transition ${
                      canaryMode === "new"
                        ? "bg-amber-600 text-white shadow-2xs"
                        : "text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    <Sparkles className="h-3.5 w-3.5" /> Deploy New Canary
                  </button>
                </div>

                {canaryMode === "existing" ? (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <label className="block text-xs">
                      <span className="font-semibold text-slate-700">Target Canary Revision</span>
                      <select
                        value={targetRevision}
                        onChange={(e) => setTargetRevision(e.target.value)}
                        disabled={candidateRevs.length === 0 || busy}
                        className="mt-1 w-full rounded-lg border border-slate-300 bg-white py-2 pr-8 pl-2.5 text-xs text-slate-900 disabled:bg-slate-100 disabled:text-slate-400"
                      >
                        {candidateRevs.length === 0 ? (
                          <option value="">No prior revision — use Deploy New Canary</option>
                        ) : (
                          candidateRevs.map((r) => (
                            <option key={r.id} value={r.revision}>
                              #{r.revisionNumber} · rev-{r.revision.slice(0, 7)} (
                              {r.image.split("/").pop()})
                            </option>
                          ))
                        )}
                      </select>
                    </label>
                    <label className="block text-xs">
                      <span className="font-semibold text-slate-700">Rollout Note (optional)</span>
                      <input
                        value={canaryNote}
                        onChange={(e) => setCanaryNote(e.target.value)}
                        placeholder="e.g. Testing new prompt + Deepgram Nova-3"
                        className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 text-xs text-slate-900"
                      />
                    </label>
                  </div>
                ) : (
                  <div className="space-y-3 rounded-xl border border-amber-200/80 bg-white p-3.5 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-slate-800">
                        Stage Brand-New Canary{" "}
                        <span className="font-normal text-slate-500">
                          (keeps stable at {100 - (weight > 0 ? weight : 10)}%)
                        </span>
                      </span>
                      <div className="inline-flex rounded-lg border border-slate-200 bg-slate-50 p-0.5">
                        <button
                          type="button"
                          onClick={() => setNewSource("code")}
                          className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-semibold ${
                            newSource === "code"
                              ? "bg-indigo-600 text-white"
                              : "text-slate-600 hover:text-slate-900"
                          }`}
                        >
                          <Code2 className="h-3 w-3" /> Inline bot.py
                        </button>
                        <button
                          type="button"
                          onClick={() => setNewSource("image")}
                          className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-[11px] font-semibold ${
                            newSource === "image"
                              ? "bg-indigo-600 text-white"
                              : "text-slate-600 hover:text-slate-900"
                          }`}
                        >
                          <Container className="h-3 w-3" /> Custom Image
                        </button>
                      </div>
                    </div>

                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <label className="block">
                        <span className="font-semibold text-slate-700">
                          {newSource === "code" ? "Base Runner Image" : "Canary Container Image"}
                        </span>
                        <input
                          value={newImage}
                          onChange={(e) => setNewImage(e.target.value)}
                          placeholder="ghcr.io/org/voice-bot:v2"
                          className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 font-mono text-xs text-slate-900"
                        />
                      </label>
                      <label className="block">
                        <span className="font-semibold text-slate-700">Rollout Note (optional)</span>
                        <input
                          value={canaryNote}
                          onChange={(e) => setCanaryNote(e.target.value)}
                          placeholder="e.g. Candidate v2 prompt / model"
                          className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2.5 py-2 text-xs text-slate-900"
                        />
                      </label>
                    </div>

                    {newSource === "code" && (
                      <div className="space-y-2">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-semibold text-slate-700">Canary bot.py Source</span>
                          <select
                            value=""
                            onChange={(e) => {
                              const tpl = BOT_TEMPLATES.find((t) => t.id === e.target.value);
                              if (tpl) {
                                setNewBotCode(tpl.code);
                                setNewCodeError(null);
                                setError(null);
                              }
                            }}
                            className="rounded-md border border-slate-200 bg-white py-1 pl-2 text-[11px] font-medium text-slate-700"
                          >
                            <option value="">Load template...</option>
                            {BOT_TEMPLATES.map((t) => (
                              <option key={t.id} value={t.id}>
                                {t.label}
                              </option>
                            ))}
                          </select>
                        </div>
                        {newCodeError && (
                          <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] text-amber-800">
                            {newCodeError}
                          </div>
                        )}
                        <CodeEditor
                          rows={9}
                          value={newBotCode}
                          placeholder={
                            newCodeLoading ? "Loading current bot.py..." : undefined
                          }
                          onChange={(val) => {
                            setNewBotCode(val);
                            if (newCodeError) setNewCodeError(null);
                          }}
                          disabled={newCodeLoading || busy}
                        />
                      </div>
                    )}
                  </div>
                )}

                <div>
                  <div className="mb-1.5 flex items-center justify-between text-xs">
                    <span className="font-semibold text-slate-700">Canary Weight</span>
                    <span className="font-mono font-semibold text-amber-700 tabular-nums">
                      {weight}%
                    </span>
                  </div>
                  <input
                    type="range"
                    min={canaryMode === "new" ? 5 : 0}
                    max={100}
                    step={5}
                    value={canaryMode === "new" && weight === 0 ? 10 : weight}
                    onChange={(e) => setWeight(Number(e.target.value))}
                    disabled={(canaryMode === "existing" && candidateRevs.length === 0) || busy}
                    className="w-full accent-amber-500"
                  />
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                    {WEIGHT_PRESETS.filter((p) => (canaryMode === "new" ? p > 0 : true)).map(
                      (p) => (
                        <button
                          key={p}
                          type="button"
                          disabled={
                            (canaryMode === "existing" && candidateRevs.length === 0) || busy
                          }
                          onClick={() => setWeight(p)}
                          className={`min-h-[26px] rounded-md px-2 py-0.5 font-mono text-[11px] font-medium transition ${
                            weight === p
                              ? "bg-amber-500 text-white"
                              : "border border-slate-200 bg-white text-slate-600 hover:border-amber-300"
                          }`}
                        >
                          {p}%
                        </button>
                      )
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      disabled={
                        busy ||
                        newCodeLoading ||
                        (canaryMode === "existing" && weight > 0 && !targetRevision)
                      }
                      onClick={() => void applyCanary()}
                      className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-indigo-700 disabled:opacity-40"
                    >
                      <Split className="h-3.5 w-3.5" />
                      {busy
                        ? "Applying..."
                        : canaryMode === "new"
                          ? `Deploy Canary (${weight > 0 ? weight : 10}%)`
                          : "Apply Traffic Split"}
                    </button>
                    {canary?.active && (
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => setConfirmPromote(true)}
                        className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-40"
                      >
                        <ArrowUpRight className="h-3.5 w-3.5" /> Promote to 100%
                      </button>
                    )}
                  </div>
                  {canary?.active && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => setConfirmAbort(true)}
                      className="inline-flex min-h-[32px] items-center gap-1.5 rounded-lg border border-rose-200 bg-white px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50"
                    >
                      <XCircle className="h-3.5 w-3.5" /> Abort Canary
                    </button>
                  )}
                </div>
              </div>
            )}
          </section>

          {/* Revision History Timeline */}
          <section className="space-y-3">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <History className="h-4 w-4 text-slate-500" />
                <h3 className="text-xs font-semibold text-slate-900">
                  Revision History ({revisions.length})
                </h3>
              </div>
              <button
                type="button"
                onClick={() => void load()}
                disabled={loading}
                className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-slate-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-600 hover:bg-slate-50"
              >
                <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} /> Refresh
              </button>
            </div>

            {loading && revisions.length === 0 ? (
              <div className="rounded-xl border border-slate-200 bg-white p-6 text-center text-xs text-slate-500">
                Loading revisions...
              </div>
            ) : (
              <div className="space-y-2.5">
                {revisions.map((rev) => (
                  <div
                    key={rev.id}
                    className={`rounded-xl border p-3.5 transition ${
                      rev.isCurrent
                        ? "border-indigo-300 bg-indigo-50/30"
                        : rev.isCanary
                          ? "border-amber-300 bg-amber-50/30"
                          : "border-slate-200 bg-white hover:border-slate-300"
                    }`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-2">
                      <div className="min-w-0 space-y-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-mono text-xs font-bold text-slate-900">
                            #{rev.revisionNumber}
                          </span>
                          <span className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-700">
                            rev-{rev.revision.slice(0, 7)}
                          </span>
                          {rev.isCurrent && (
                            <span className="rounded-full bg-indigo-600 px-2 py-0.5 text-[10px] font-semibold text-white">
                              Current Stable
                            </span>
                          )}
                          {rev.isCanary && (
                            <span className="rounded-full bg-amber-500 px-2 py-0.5 text-[10px] font-semibold text-white">
                              Canary {canary?.weight ?? 0}%
                            </span>
                          )}
                          {rev.isRollback && (
                            <span className="rounded-full bg-slate-200 px-2 py-0.5 text-[10px] font-semibold text-slate-700">
                              Rollback
                            </span>
                          )}
                          {rev.hasBotCode && (
                            <span className="inline-flex items-center gap-0.5 rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[10px] font-medium text-indigo-700">
                              <Code2 className="h-2.5 w-2.5" /> bot.py
                            </span>
                          )}
                        </div>
                        <div className="truncate font-mono text-[11px] text-slate-600">
                          {rev.image} · {rev.agentProfile}
                        </div>
                        {rev.note && <div className="text-xs text-slate-700">{rev.note}</div>}
                        <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-500 tabular-nums">
                          <span>{formatShortDateTime(rev.createdAt)}</span>
                          {rev.createdBy && <span>by {rev.createdBy}</span>}
                          <span>
                            {rev.metrics.totalSessions} calls ·{" "}
                            {rev.metrics.errorRate.toFixed(1)}% err
                          </span>
                        </div>
                      </div>

                      {canOperate && !rev.isCurrent && (
                        <div className="flex shrink-0 items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => {
                              setCanaryMode("existing");
                              setTargetRevision(rev.revision);
                              if (weight === 0) setWeight(10);
                            }}
                            className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-amber-200 bg-white px-2 py-1 text-[11px] font-medium text-amber-800 hover:bg-amber-50"
                            title="Select for canary rollout"
                          >
                            <GitBranch className="h-3 w-3" /> Canary
                          </button>
                          <button
                            type="button"
                            onClick={() => setRollbackTarget(rev)}
                            className="inline-flex min-h-[28px] items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-700 hover:border-indigo-300 hover:bg-indigo-50 hover:text-indigo-700"
                          >
                            <RotateCcw className="h-3 w-3" /> Rollback
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        </div>
      </SlideOverDrawer>

      <ConfirmDialog
        open={Boolean(rollbackTarget)}
        title={`Roll back '${agent?.name}' to rev #${rollbackTarget?.revisionNumber}?`}
        description={`Restores container image, env, secrets, and inline bot.py from rev-${rollbackTarget?.revision.slice(0, 7)} and clears any active canary split. Active calls will drain gracefully without interruption.`}
        confirmLabel="Confirm Rollback"
        tone="primary"
        busy={busy}
        onConfirm={() => void handleRollback()}
        onCancel={() => setRollbackTarget(null)}
      />

      <ConfirmDialog
        open={confirmPromote}
        title={`Promote canary rev-${(canary?.canaryRevision || "").slice(0, 7)} to 100% stable?`}
        description="Replaces the stable agent spec (and inline bot.py if applicable) with the active canary release and drains remaining old-revision pods cleanly."
        confirmLabel="Promote to Stable"
        tone="primary"
        busy={busy}
        onConfirm={() => void handlePromote()}
        onCancel={() => setConfirmPromote(false)}
      />

      <ConfirmDialog
        open={confirmAbort}
        title={`Abort canary rollout on '${agent?.name}'?`}
        description="Sets canary traffic weight back to 0% and recycles idle canary warm pods. Active canary sessions finish gracefully."
        confirmLabel="Abort Canary"
        busy={busy}
        onConfirm={() => void handleAbort()}
        onCancel={() => setConfirmAbort(false)}
      />
    </>
  );
}
