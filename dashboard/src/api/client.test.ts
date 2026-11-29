import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  api,
  formatApiError,
  getActiveNamespace,
  podDisplayState,
  setActiveNamespace,
  type PodSummary
} from "./client";

function jsonResponse(
  body: unknown,
  init: { status?: number; statusText?: string; headers?: Record<string, string> } = {}
): Response {
  return new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status: init.status ?? 200,
    statusText: init.statusText ?? "OK",
    headers: { "Content-Type": "application/json", ...init.headers }
  });
}

describe("dashboard api client", () => {
  const fetchMock = vi.fn<typeof fetch>();

  beforeEach(() => {
    vi.stubGlobal("fetch", fetchMock);
    window.localStorage.clear();
    setActiveNamespace("voiceplane-agents");
  });

  afterEach(() => {
    fetchMock.mockReset();
    vi.unstubAllGlobals();
  });

  it("normalizes error messages with formatApiError", () => {
    expect(formatApiError(new Error("403: Access denied"))).toBe("Access denied");
    expect(formatApiError(new Error("Error: 500: Internal boom"))).toBe("Internal boom");
    expect(formatApiError("401: Session expired")).toBe("Session expired");
    expect(formatApiError(null)).toBe("Unknown error");
  });

  it("parses gateway JSON error, detail string, validation array, and raw text errors", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse({ error: "Quota exceeded" }, { status: 429 }));
    await expect(api.listAgents()).rejects.toThrow("429: Quota exceeded");

    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "Invalid credentials" }, { status: 401 }));
    await expect(api.getAuthMe()).rejects.toThrow("401: Invalid credentials");

    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        {
          detail: [
            { loc: ["body", "scaling", "maxAgents"], msg: "must be >= 1" },
            { loc: ["body", "image"], msg: "field required" }
          ]
        },
        { status: 422 }
      )
    );
    await expect(api.listAgents()).rejects.toThrow(
      "422: scaling.maxAgents: must be >= 1; image: field required"
    );

    fetchMock.mockResolvedValueOnce(
      new Response("Bad Gateway Upstream", { status: 502, statusText: "Bad Gateway" })
    );
    await expect(api.getOverview()).rejects.toThrow("502: Bad Gateway Upstream");
  });

  it("uses cookie-only credentials, active namespace query param, and never sends localStorage bearer tokens", async () => {
    window.localStorage.setItem("token", "should-never-be-sent");
    setActiveNamespace("org-alpha");
    expect(getActiveNamespace()).toBe("org-alpha");
    expect(window.localStorage.getItem("voiceplane_active_namespace")).toBe("org-alpha");

    fetchMock.mockResolvedValueOnce(jsonResponse([]));
    await api.listAgents();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/v1/agents?namespace=org-alpha");
    expect(init?.credentials).toBe("include");
    const headers = init?.headers as Record<string, string>;
    expect(headers["Content-Type"]).toBe("application/json");
    expect(headers.Authorization).toBeUndefined();

    // Empty namespace resets to default voiceplane-agents
    setActiveNamespace("");
    expect(getActiveNamespace()).toBe("voiceplane-agents");
  });

  it("isolates SmallWebRTC session proxy requests with credentials: omit, Bearer sessionToken, and relative path", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ sdp: "v=0...", type: "answer", pc_id: "pc-1" })
    );

    const answer = await api.sendSmallWebRtcOffer(
      "https://gw.example.com/v1/public/demo/sessions/s-1/api/offer?foo=1",
      { sdp: "v=0-offer", type: "offer" },
      "sess-tok-abc"
    );
    expect(answer.pc_id).toBe("pc-1");

    const [offerUrl, offerInit] = fetchMock.mock.calls[0];
    expect(offerUrl).toBe("/v1/public/demo/sessions/s-1/api/offer?foo=1");
    expect(offerInit?.method).toBe("POST");
    expect(offerInit?.credentials).toBe("omit");
    const offerHeaders = (offerInit?.headers ?? {}) as Record<string, string>;
    expect(offerHeaders.Authorization).toBe("Bearer sess-tok-abc");

    // PATCH candidates without token omits Authorization and keeps credentials: omit
    fetchMock.mockResolvedValueOnce(jsonResponse({ status: "ok" }));
    await api.patchSmallWebRtcCandidates(
      "/v1/public/demo/sessions/s-1/api/offer",
      {
        pc_id: "pc-1",
        candidates: [{ candidate: "cand-1", sdp_mid: "0", sdp_mline_index: 0 }]
      },
      null
    );
    const [patchUrl, patchInit] = fetchMock.mock.calls[1];
    expect(patchUrl).toBe("/v1/public/demo/sessions/s-1/api/offer");
    expect(patchInit?.method).toBe("PATCH");
    expect(patchInit?.credentials).toBe("omit");
    const patchHeaders = (patchInit?.headers ?? {}) as Record<string, string>;
    expect(patchHeaders.Authorization).toBeUndefined();
  });

  it("parses cursor pagination headers in listSessionsPage", async () => {
    setActiveNamespace("org-beta");
    fetchMock.mockResolvedValueOnce(
      jsonResponse([{ sessionId: "s-1" }], {
        headers: { "X-Next-Cursor": "1732800000000000:s-1" }
      })
    );
    const page1 = await api.listSessionsPage("demo-bot", {
      status: "completed",
      search: "s-1",
      limit: 25
    });
    expect(page1.rows).toHaveLength(1);
    expect(page1.nextCursor).toBe("1732800000000000:s-1");
    expect(page1.hasCursorHeader).toBe(true);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions?agent=demo-bot&status=completed&search=s-1&limit=25&namespace=org-beta"
    );

    // Older gateway without X-Next-Cursor header
    fetchMock.mockResolvedValueOnce(jsonResponse([]));
    const page2 = await api.listSessionsPage(undefined, { cursor: "1732800000000000:s-1" });
    expect(page2.nextCursor).toBeNull();
    expect(page2.hasCursorHeader).toBe(false);
    expect(fetchMock.mock.calls[1][0]).toBe(
      "/v1/sessions?cursor=1732800000000000%3As-1&namespace=org-beta"
    );
  });

  it("computes podDisplayState preserving active/draining during termination", () => {
    const base: PodSummary = {
      name: "p-1",
      namespace: "voiceplane-agents",
      agentName: "bot",
      revision: "r1",
      state: "warm",
      ready: true,
      phase: "Running"
    };
    expect(podDisplayState({ ...base, terminating: false })).toBe("warm");
    expect(podDisplayState({ ...base, terminating: true })).toBe("terminating");
    expect(podDisplayState({ ...base, state: "active", terminating: true })).toBe("active");
    expect(podDisplayState({ ...base, state: "draining", terminating: true })).toBe("draining");
  });
});
