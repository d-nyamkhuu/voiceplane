import { defineConfig, devices } from "@playwright/test";

// Browser end-to-end suite: clicks through the real dashboard served by a running Voiceplane
// release (by default the kind cluster from `make kind-e2e-enterprise` on http://localhost:8000).
// Run with `make kind-e2e-ui`, or `npm run e2e` with VOICEPLANE_ADMIN_PASSWORD set.
const baseURL = (process.env.VOICEPLANE_UI_URL ?? "http://localhost:8000").replace(/\/+$/, "");

export const ADMIN_STATE = "e2e/.auth/admin.json";

export default defineConfig({
  testDir: "./e2e",
  outputDir: "./e2e/.results",
  // Tests share one cluster (and one admin account), so they run one at a time.
  fullyParallel: false,
  workers: 1,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  timeout: 60_000,
  expect: { timeout: 10_000 },
  reporter: [["list"], ["html", { outputFolder: "e2e/.report", open: "never" }]],
  use: {
    baseURL,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: "retain-on-failure"
  },
  projects: [
    // Signs in once; its teardown sweeps leftover ui-* resources after every run.
    { name: "setup", testMatch: /.*\.setup\.ts/, teardown: "cleanup" },
    { name: "cleanup", testMatch: /.*\.teardown\.ts/ },
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"], storageState: ADMIN_STATE },
      dependencies: ["setup"],
      testIgnore: /.*\.(setup|teardown)\.ts/
    }
  ]
});
