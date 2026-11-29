import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  api,
  getActiveNamespace,
  setActiveNamespace,
  type AuthConfig,
  type AuthMeResponse,
  type ProjectRecord
} from "../api/client";
import { useAuthSession } from "./useAuthSession";

const ENFORCED_CFG: AuthConfig = {
  authMode: "enforced",
  authRequired: true,
  localLoginEnabled: true,
  oauth2Enabled: false
};

function makeAuthMe(overrides?: Partial<AuthMeResponse["user"]>, authenticated = true): AuthMeResponse {
  return {
    authenticated,
    authMode: "enforced",
    defaultNamespace: "voiceplane-agents",
    user: {
      id: "u-1",
      email: "op@acme.test",
      name: "Operator",
      role: "operator",
      authType: "user_jwt",
      allowedNamespaces: ["org-a"],
      ...overrides
    }
  };
}

const PROJECTS: ProjectRecord[] = [
  {
    id: "p-a",
    name: "Org A",
    namespace: "org-a",
    description: "Primary org",
    createdAt: "2026-11-28T00:00:00Z"
  }
];

describe("useAuthSession", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, "", "/");
    setActiveNamespace("voiceplane-agents");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("bootstraps auth state, falls back from unauthorized namespace, and refreshes on projects-changed", async () => {
    // Persisted namespace is unauthorized for this single-org operator
    setActiveNamespace("org-forbidden");

    vi.spyOn(api, "getAuthConfig").mockResolvedValue(ENFORCED_CFG);
    vi.spyOn(api, "getAuthMe").mockResolvedValue(makeAuthMe({ allowedNamespaces: ["org-a"] }));
    const listProjectsSpy = vi.spyOn(api, "listProjects").mockResolvedValue(PROJECTS);

    const setActiveNs = vi.fn<(ns: string) => void>();
    const { result } = renderHook(() => useAuthSession(setActiveNs));

    await waitFor(() => expect(result.current.authChecked).toBe(true));

    expect(result.current.showLogin).toBe(false);
    expect(result.current.authError).toBeNull();
    expect(result.current.authConfig).toEqual(ENFORCED_CFG);
    expect(result.current.authMe?.user.email).toBe("op@acme.test");
    expect(result.current.projects).toEqual(PROJECTS);
    expect(setActiveNs).toHaveBeenCalledWith("org-a");
    expect(getActiveNamespace()).toBe("org-a");

    // Dispatching voiceplane:projects-changed reloads the project list
    const updatedProjects: ProjectRecord[] = [
      ...PROJECTS,
      {
        id: "p-b",
        name: "Org B",
        namespace: "org-b",
        description: "New org",
        createdAt: "2026-11-28T01:00:00Z"
      }
    ];
    listProjectsSpy.mockResolvedValueOnce(updatedProjects);
    act(() => {
      window.dispatchEvent(new Event("voiceplane:projects-changed"));
    });
    await waitFor(() => expect(result.current.projects).toEqual(updatedProjects));

    // markSignedOut clears authMe and opens login gate
    act(() => {
      result.current.markSignedOut();
    });
    expect(result.current.authMe).toBeNull();
    expect(result.current.showLogin).toBe(true);
  });

  it("gates UI with showLogin=true when auth is enforced and /auth/me returns 401 or unauthenticated", async () => {
    vi.spyOn(api, "getAuthConfig").mockResolvedValue(ENFORCED_CFG);
    vi.spyOn(api, "getAuthMe").mockRejectedValue(new Error("401: Unauthorized"));
    const listProjectsSpy = vi.spyOn(api, "listProjects").mockResolvedValue([]);

    const setActiveNs = vi.fn<(ns: string) => void>();
    const { result } = renderHook(() => useAuthSession(setActiveNs));

    await waitFor(() => expect(result.current.authChecked).toBe(true));
    expect(result.current.showLogin).toBe(true);
    expect(result.current.authMe).toBeNull();
    expect(listProjectsSpy).not.toHaveBeenCalled();
  });

  it("sets authError when gateway is unreachable and recovers on checkAuth()", async () => {
    const getCfgSpy = vi
      .spyOn(api, "getAuthConfig")
      .mockRejectedValueOnce(new Error("503: Gateway unreachable"));
    vi.spyOn(api, "getAuthMe").mockResolvedValue(makeAuthMe({ role: "system_admin", allowedNamespaces: ["*"] }));
    vi.spyOn(api, "listProjects").mockResolvedValue([]);

    const setActiveNs = vi.fn<(ns: string) => void>();
    const { result } = renderHook(() => useAuthSession(setActiveNs));

    await waitFor(() => expect(result.current.authChecked).toBe(true));
    expect(result.current.authError).toBe("Gateway unreachable");

    // Gateway comes back online -> checkAuth clears authError and loads user
    getCfgSpy.mockResolvedValueOnce(ENFORCED_CFG);
    await act(async () => {
      await result.current.checkAuth();
    });
    expect(result.current.authError).toBeNull();
    expect(result.current.showLogin).toBe(false);
    expect(result.current.authMe?.user.role).toBe("system_admin");
  });
});
