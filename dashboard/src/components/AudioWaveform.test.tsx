import { render, screen } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AudioWaveform } from "./AudioWaveform";

function createMockCanvasContext() {
  const fillStyles: string[] = [];
  let currentFill = "";
  const ctx = {
    save: vi.fn<() => void>(),
    restore: vi.fn<() => void>(),
    scale: vi.fn<(x: number, y: number) => void>(),
    clearRect: vi.fn<(x: number, y: number, w: number, h: number) => void>(),
    beginPath: vi.fn<() => void>(),
    roundRect: vi.fn<(x: number, y: number, w: number, h: number, r: number) => void>(),
    fill: vi.fn<() => void>(() => {
      fillStyles.push(currentFill);
    }),
    get fillStyle() {
      return currentFill;
    },
    set fillStyle(val: string) {
      currentFill = val;
    }
  };
  return { ctx, fillStyles };
}

describe("AudioWaveform", () => {
  let fillStyles: string[];
  let ctxMock: ReturnType<typeof createMockCanvasContext>["ctx"];
  let rafQueue: Array<{ id: number; cb: FrameRequestCallback }>;
  let nextRafId: number;
  let cancelRafSpy: ReturnType<typeof vi.fn<(id: number) => void>>;

  beforeEach(() => {
    const created = createMockCanvasContext();
    ctxMock = created.ctx;
    fillStyles = created.fillStyles;
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(
      ctxMock as unknown as CanvasRenderingContext2D
    );

    rafQueue = [];
    nextRafId = 1;
    vi.stubGlobal(
      "requestAnimationFrame",
      vi.fn((cb: FrameRequestCallback) => {
        const id = nextRafId++;
        rafQueue.push({ id, cb });
        return id;
      })
    );
    cancelRafSpy = vi.fn<(id: number) => void>();
    vi.stubGlobal("cancelAnimationFrame", cancelRafSpy);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("renders idle bars and 0% badges without starting requestAnimationFrame when disconnected", () => {
    const micAnalyserRef = createRef<AnalyserNode | null>();
    const micSourceRef = createRef<MediaStreamAudioSourceNode | null>();
    const agentAnalyserRef = createRef<AnalyserNode | null>();

    render(
      <AudioWaveform
        connected={false}
        micAnalyserRef={micAnalyserRef}
        micSourceRef={micSourceRef}
        agentAnalyserRef={agentAnalyserRef}
        barCount={12}
      />
    );

    expect(screen.getByText("Live Audio & Latency")).toBeInTheDocument();
    expect(screen.getByLabelText("Live audio waveform")).toBeInTheDocument();
    expect(screen.getAllByText("0%")).toHaveLength(2);
    expect(ctxMock.roundRect).toHaveBeenCalledTimes(12);
    expect(fillStyles).toEqual(Array(12).fill("rgba(203, 213, 225, 0.9)"));
    expect(rafQueue).toHaveLength(0);
  });

  it("animates mic/agent analysers on rAF, updates percentage spans, and cancels rAF on unmount", () => {
    const micAnalyser = {
      getByteFrequencyData: vi.fn<(bins: Uint8Array) => void>((bins) => {
        bins.fill(128);
      })
    } as unknown as AnalyserNode;
    const agentAnalyser = {
      getByteFrequencyData: vi.fn<(bins: Uint8Array) => void>((bins) => {
        bins.fill(255);
      })
    } as unknown as AnalyserNode;

    const micAnalyserRef = { current: micAnalyser };
    const micSourceRef = { current: {} as MediaStreamAudioSourceNode };
    const agentAnalyserRef = { current: agentAnalyser };

    const { unmount } = render(
      <AudioWaveform
        connected={true}
        micAnalyserRef={micAnalyserRef}
        micSourceRef={micSourceRef}
        agentAnalyserRef={agentAnalyserRef}
        barCount={10}
      />
    );

    expect(rafQueue).toHaveLength(1);

    // First rAF tick at ts=10ms (< 33ms) is throttled and does not draw
    const first = rafQueue.shift()!;
    first.cb(10);
    expect(ctxMock.roundRect).not.toHaveBeenCalled();

    // Second rAF tick at ts=50ms (>= 33ms) samples analysers and renders 5 indigo + 5 emerald bars
    const second = rafQueue.shift()!;
    second.cb(50);
    expect(micAnalyser.getByteFrequencyData).toHaveBeenCalledTimes(1);
    expect(agentAnalyser.getByteFrequencyData).toHaveBeenCalledTimes(1);
    expect(ctxMock.roundRect).toHaveBeenCalledTimes(10);
    expect(fillStyles.slice(0, 5)).toEqual(Array(5).fill("#4f46e5"));
    expect(fillStyles.slice(5, 10)).toEqual(Array(5).fill("#10b981"));

    // Mic = round((128/255)*160) = 80%, Agent = min(100, round(1*160)) = 100%
    expect(screen.getByText("80%")).toBeInTheDocument();
    expect(screen.getByText("100%")).toBeInTheDocument();

    const latestScheduledId = rafQueue[rafQueue.length - 1].id;
    unmount();
    expect(cancelRafSpy).toHaveBeenCalledWith(latestScheduledId);
  });
});
