import { afterEach, describe, expect, it } from "vitest";
import { readRouteFromUrl, writeRouteToUrl } from "./routing";

describe("routing", () => {
  afterEach(() => window.history.replaceState({}, "", "/"));

  it("falls back to overview for unknown tabs and keeps the org", () => {
    window.history.replaceState({}, "", "/not-a-tab?org=acme");
    expect(readRouteFromUrl()).toEqual({ tab: "overview", org: "acme" });
    window.history.replaceState({}, "", "/sessions/");
    expect(readRouteFromUrl()).toEqual({ tab: "sessions", org: null });
  });

  it("round-trips a route and does not push duplicate history entries", () => {
    window.history.replaceState({}, "", "/");
    const before = window.history.length;
    writeRouteToUrl("agents", "team-a");
    expect(window.location.pathname).toBe("/agents");
    expect(readRouteFromUrl()).toEqual({ tab: "agents", org: "team-a" });
    writeRouteToUrl("agents", "team-a");
    expect(window.history.length).toBe(before + 1);
  });
});
