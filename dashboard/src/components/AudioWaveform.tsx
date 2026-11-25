import { useEffect, useRef, type RefObject } from "react";

interface AudioWaveformProps {
  connected: boolean;
  micAnalyserRef: RefObject<AnalyserNode | null>;
  micSourceRef: RefObject<MediaStreamAudioSourceNode | null>;
  agentAnalyserRef: RefObject<AnalyserNode | null>;
  barCount?: number;
}

/**
 * Isolated canvas waveform + live dB-percentage badges.
 * Draws directly to <canvas> and updates badge spans via refs in requestAnimationFrame
 * so live audio metering causes zero React re-renders on the parent Playground page.
 */
export function AudioWaveform({
  connected,
  micAnalyserRef,
  micSourceRef,
  agentAnalyserRef,
  barCount = 44
}: AudioWaveformProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const micPctRef = useRef<HTMLSpanElement | null>(null);
  const agentPctRef = useRef<HTMLSpanElement | null>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx2d = canvas.getContext("2d");
    if (!ctx2d) return;

    const halfBars = Math.floor(barCount / 2);
    const micBins = new Uint8Array(64);
    const agentBins = new Uint8Array(64);

    const drawBars = (heights: number[], active: boolean) => {
      const dpr = window.devicePixelRatio || 1;
      const cssW = canvas.clientWidth || 400;
      const cssH = canvas.clientHeight || 128;
      if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
        canvas.width = Math.round(cssW * dpr);
        canvas.height = Math.round(cssH * dpr);
      }
      ctx2d.save();
      ctx2d.scale(dpr, dpr);
      ctx2d.clearRect(0, 0, cssW, cssH);

      const barW = 4;
      const gap = 4;
      const totalW = barCount * barW + (barCount - 1) * gap;
      const startX = Math.max(8, (cssW - totalW) / 2);
      const maxH = cssH - 20;

      for (let i = 0; i < barCount; i++) {
        const pct = heights[i] ?? 8;
        const h = Math.max(6, (pct / 100) * maxH);
        const x = startX + i * (barW + gap);
        const y = (cssH - h) / 2;
        ctx2d.fillStyle = !active
          ? "rgba(203, 213, 225, 0.9)"
          : i >= halfBars
            ? "#10b981"
            : "#4f46e5";
        ctx2d.beginPath();
        ctx2d.roundRect(x, y, barW, h, 2);
        ctx2d.fill();
      }
      ctx2d.restore();
    };

    if (!connected) {
      drawBars(Array<number>(barCount).fill(8), false);
      if (micPctRef.current) micPctRef.current.textContent = "0%";
      if (agentPctRef.current) agentPctRef.current.textContent = "0%";
      return;
    }

    let rafId = 0;
    let lastDraw = 0;
    const heights = Array.from<number>({ length: barCount }).fill(8);

    const tick = (ts: number) => {
      rafId = requestAnimationFrame(tick);
      if (ts - lastDraw < 33) return;
      lastDraw = ts;

      if (micAnalyserRef.current && micSourceRef.current) {
        micAnalyserRef.current.getByteFrequencyData(micBins);
      } else {
        micBins.fill(0);
      }
      if (agentAnalyserRef.current) {
        agentAnalyserRef.current.getByteFrequencyData(agentBins);
      } else {
        agentBins.fill(0);
      }

      let micSum = 0;
      let agentSum = 0;
      for (let i = 0; i < halfBars; i++) {
        const mVal = micBins[Math.min(micBins.length - 1, i)] / 255;
        micSum += mVal;
        heights[i] = Math.max(8, Math.round(mVal * 92));
      }
      for (let i = 0; i < barCount - halfBars; i++) {
        const aVal = agentBins[Math.min(agentBins.length - 1, i)] / 255;
        agentSum += aVal;
        heights[halfBars + i] = Math.max(8, Math.round(aVal * 92));
      }

      drawBars(heights, true);
      if (micPctRef.current) {
        micPctRef.current.textContent = `${Math.min(100, Math.round((micSum / halfBars) * 160))}%`;
      }
      if (agentPctRef.current) {
        agentPctRef.current.textContent = `${Math.min(100, Math.round((agentSum / halfBars) * 160))}%`;
      }
    };

    rafId = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(rafId);
  }, [agentAnalyserRef, barCount, connected, micAnalyserRef, micSourceRef]);

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold text-slate-900">Live Audio &amp; Latency</h2>
        <div className="flex items-center gap-3 text-[11px] font-medium">
          <span className="inline-flex items-center gap-1.5 text-indigo-700">
            <span className="h-2 w-2 rounded-full bg-indigo-600" />
            Your Mic (<span ref={micPctRef}>0%</span>)
          </span>
          <span className="inline-flex items-center gap-1.5 text-emerald-700">
            <span className="h-2 w-2 rounded-full bg-emerald-500" />
            Agent Audio (<span ref={agentPctRef}>0%</span>)
          </span>
        </div>
      </div>
      <div className="mt-3 flex h-32 items-center justify-center rounded-xl border border-slate-200 bg-[radial-gradient(#cbd5e1_1px,transparent_1px)] [background-size:14px_14px] px-4">
        <canvas ref={canvasRef} className="h-full w-full" aria-label="Live audio waveform" />
      </div>
    </>
  );
}
