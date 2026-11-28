import { renderHook, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  api,
  type AgentResponse,
  type SecretSetSummary
} from "../api/client";
import { useClusterData } from "./useClusterData";

function makeAgent(name: string, namespace: string): AgentResponse {
  return {
    name,
    namespace,
    revision: "rev1234",
    phase: "Ready",
    spec: {
      image: "voiceplane/runner-base:dev",
      agentProfile: "agent-1x",
      scaling: {
        minAgents: 1,
        maxAgents: 5,
        cooldownSeconds: 300,
        reusePolicy: "Never",
        coldStartTimeoutSeconds: 60
      },
      session: {
        maxDurationSeconds: 3600,
        idleTimeoutSeconds: 300,
        drainGracePeriodSeconds: 3600
      },
      transports: { default: "livekit" },
      secretRefs: []
    },
    counts: { pending: 0, warm: 1, active: 0, draining: 0, total: 1 }
  };
}

function makeSecret(name: string, namespace: string): SecretSetSummary {
  return { name, namespace, type: "Opaque", keys: ["OPENAI_API_KEY"] };
}

describe("useClusterData (H-19 org-switch isolation)", () => {
  it("immediately clears previous org data on org switch and never leaks it if the new org fetch fails", async () => {
    const orgAAgents = [makeAgent("org-a-bot", "org-a")];
    const orgASecrets = [makeSecret("org-a-secret", "org-a")];

    let failNext = false;
    let resolveOrgBAgents: ((v: AgentResponse[]) => void) | null = null;
    vi.spyOn(api, "listAgents").mockImplementation(() => {
      if (failNext) return Promise.reject(new Error("500: org-b unavailable"));
      if (resolveOrgBAgents === null && failNext) return Promise.resolve([]);
      return Promise.resolve(orgAAgents);
    });
    vi.spyOn(api, "listSecrets").mockImplementation(() => {
      if (failNext) return Promise.reject(new Error("500: org-b unavailable"));
      return Promise.resolve(orgASecrets);
    });

    const onUnauthorized = vi.fn<() => void>();
    const { result, rerender } = renderHook(
      (props: { activeNs: string; showLogin?: boolean }) =>
        useClusterData({
          authChecked: true,
          showLogin: props.showLogin ?? false,
          canOperate: true,
          activeNs: props.activeNs,
          tab: "secrets",
          onUnauthorized
        }),
      { initialProps: { activeNs: "org-a", showLogin: false } }
    );

    await waitFor(() => expect(result.current.agents).toEqual(orgAAgents));
    expect(result.current.secrets).toEqual(orgASecrets);
    expect(result.current.initialLoading).toBe(false);

    // Switch to org-b while org-b's fetch is pending or fails.
    failNext = true;
    rerender({ activeNs: "org-b", showLogin: false });

    // On the very first render after org switch, org-a's objects MUST NOT be exposed.
    expect(result.current.agents).toEqual([]);
    expect(result.current.secrets).toEqual([]);
    expect(result.current.overview).toBeNull();
    expect(result.current.initialLoading).toBe(true);

    await waitFor(() => expect(result.current.error).toContain("org-b unavailable"));
    // Even after org-b fetch fails, org-a's objects remain completely hidden.
    expect(result.current.agents).toEqual([]);
    expect(result.current.secrets).toEqual([]);

    // Switching to org-c with pending fetch clears org-b's error banner immediately.
    vi.spyOn(api, "listAgents").mockImplementation(
      () =>
        new Promise<AgentResponse[]>((r) => {
          resolveOrgBAgents = r;
        })
    );
    vi.spyOn(api, "listSecrets").mockResolvedValue([]);
    rerender({ activeNs: "org-c", showLogin: false });
    expect(result.current.error).toBeNull();
    expect(result.current.agents).toEqual([]);
    expect(resolveOrgBAgents).toBeTruthy();

    // Signing out hides all cached data immediately.
    rerender({ activeNs: "org-a", showLogin: true });
    expect(result.current.agents).toEqual([]);
    expect(result.current.secrets).toEqual([]);
  });
});
