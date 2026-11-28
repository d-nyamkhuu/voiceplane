import { describe, expect, it } from "vitest";
import { clusterResourcesFor } from "./clusterResources";

describe("clusterResourcesFor", () => {
  it("overview polls everything it renders", () => {
    expect(clusterResourcesFor("overview", { canOperate: true })).toEqual({
      live: ["agents", "overview", "pods", "secrets", "sessions"],
      once: []
    });
    expect(clusterResourcesFor("overview", { canOperate: false }).live).not.toContain("secrets");
  });

  it("agents loads overview once (runner image) and polls agents/pods/secrets", () => {
    expect(clusterResourcesFor("agents", { canOperate: true })).toEqual({
      live: ["agents", "pods", "secrets"],
      once: ["overview"]
    });
  });

  it("pages that fetch their own data send nothing app-wide", () => {
    for (const tab of ["sessions", "webhooks", "apikeys", "users", "audit"]) {
      expect(clusterResourcesFor(tab, { canOperate: true })).toEqual({ live: [], once: [] });
    }
  });

  it("playground only polls agents, sip polls its pickers", () => {
    expect(clusterResourcesFor("playground", { canOperate: true })).toEqual({
      live: ["agents"],
      once: []
    });
    expect(clusterResourcesFor("sip", { canOperate: true })).toEqual({
      live: ["agents", "secrets"],
      once: []
    });
  });

  it("palette and log drawer add what they read", () => {
    expect(clusterResourcesFor("sessions", { canOperate: true, logDrawerOpen: true }).live).toEqual(
      ["pods"]
    );
    expect(clusterResourcesFor("agents", { canOperate: false, paletteOpen: true })).toEqual({
      live: ["agents", "pods"],
      once: ["overview"]
    });
  });
});
