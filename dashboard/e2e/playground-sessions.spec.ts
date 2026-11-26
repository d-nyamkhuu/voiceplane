import { expect, test, type Page } from "@playwright/test";
import { ADMIN_STATE } from "../playwright.config";
import { QUICK_EXIT_BOT, TONE_BOT } from "./bots";
import { apiFromPage, failOnPageErrors, uniqueName } from "./support";

const NS = "voiceplane-agents";
const AGENT = uniqueName("ui-tone");
const QUICK = uniqueName("ui-quick");

// A real browser call: Chromium's fake microphone feeds a tone into WebRTC.
test.use({
  permissions: ["microphone"],
  launchOptions: {
    args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"]
  }
});
test.describe.configure({ mode: "serial" });

interface SessionJson {
  sessionId: string;
  status: string;
}

async function sessionsFor(page: Page, agent = AGENT): Promise<SessionJson[]> {
  const r = await apiFromPage<SessionJson[]>(
    page,
    "GET",
    `/v1/sessions?namespace=${NS}&agent=${agent}&limit=25`
  );
  return r.json ?? [];
}

async function waitForWarmPod(page: Page, agent = AGENT) {
  await expect
    .poll(
      async () => {
        const r = await apiFromPage<Array<{ name: string; counts: { warm: number } }>>(
          page,
          "GET",
          `/v1/agents?namespace=${NS}`
        );
        return r.json?.find((a) => a.name === agent)?.counts.warm ?? 0;
      },
      { timeout: 150_000, intervals: [2_000], message: `waiting for a warm ${agent} pod` }
    )
    .toBeGreaterThan(0);
}

async function startCall(page: Page, agent = AGENT): Promise<string> {
  await page.goto("/playground");
  await waitForWarmPod(page, agent);
  await page.reload();
  const before = new Set((await sessionsFor(page, agent)).map((s) => s.sessionId));
  const select = page.getByLabel("Target Agent");
  await expect(select.locator(`option[value="${agent}"]`)).toHaveCount(1);
  await select.selectOption(agent);
  await expect(select).toHaveValue(agent);
  await page.getByRole("button", { name: "LiveKit", exact: true }).click();
  // The choice must survive background data refreshes (the page polls cluster state).
  await page.waitForTimeout(6_000);
  await expect(select).toHaveValue(agent);
  await page.getByRole("button", { name: "Start & Connect" }).click();
  await expect(page.getByText(/^Live · /)).toBeVisible({ timeout: 60_000 });
  let sessionId = "";
  await expect
    .poll(async () => {
      const s = (await sessionsFor(page, agent)).find((x) => !before.has(x.sessionId));
      sessionId = s?.sessionId ?? "";
      return s?.sessionId;
    })
    .toBeTruthy();
  return sessionId;
}

async function agentAudioPercent(page: Page): Promise<number> {
  const text = (await page.getByText(/Agent Audio \(/).first().textContent()) ?? "";
  return Number(/Agent Audio \(\s*(\d+)%/.exec(text)?.[1] ?? 0);
}

test.beforeAll(async ({ browser }) => {
  const ctx = await browser.newContext({ storageState: ADMIN_STATE });
  const page = await ctx.newPage();
  await page.goto("/agents");
  for (const [name, code] of [
    [AGENT, TONE_BOT],
    [QUICK, QUICK_EXIT_BOT]
  ]) {
    const r = await apiFromPage(page, "POST", "/v1/agents", {
      name,
      namespace: NS,
      botCode: code,
      spec: {
        image: "voiceplane/runner-base:dev",
        agentProfile: "agent-1x",
        scaling: { minAgents: 1, maxAgents: 3, reusePolicy: "Never" },
        transports: { default: "livekit" }
      }
    });
    expect(r.status, JSON.stringify(r.json)).toBe(200);
  }
  await ctx.close();
});

test.afterAll(async ({ browser }) => {
  const ctx = await browser.newContext({ storageState: ADMIN_STATE });
  const page = await ctx.newPage();
  await page.goto("/agents");
  await apiFromPage(page, "DELETE", `/v1/agents/${AGENT}?namespace=${NS}`);
  await apiFromPage(page, "DELETE", `/v1/agents/${QUICK}?namespace=${NS}`);
  await ctx.close();
});

test("place a LiveKit call from the playground, hear the agent, hang up, inspect it in Sessions", async ({
  page
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  const sessionId = await startCall(page);

  // Both directions carry audio: our fake mic and the bot's tone.
  await expect.poll(() => agentAudioPercent(page), { timeout: 30_000 }).toBeGreaterThan(0);
  await expect(page.getByText(/Your Mic \(\s*[1-9]\d*%/)).toBeVisible();
  await expect(page.getByText(/LiveKit connected to room/)).toBeVisible();

  await page.getByRole("button", { name: "Hang Up" }).click();
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await expect
    .poll(async () => (await sessionsFor(page)).find((s) => s.sessionId === sessionId)?.status, {
      timeout: 30_000
    })
    .not.toBe("active");

  await page.goto("/sessions");
  await page.getByPlaceholder(/Search session ID/).fill(sessionId.slice(0, 12));
  await page.getByRole("button", { name: `Open call timeline for ${sessionId.slice(0, 12)}` }).click();
  const viewer = page.getByRole("dialog", { name: `Call Session Viewer · ${AGENT}` });
  await expect(viewer).toBeVisible();
  await expect(viewer.getByText(/Session started on/)).toBeVisible();
  // The bot's transcript event is listed, but its text is redacted: transcript capture is
  // opt-in per agent (spec.observability.captureTranscripts).
  await expect(viewer.getByText("Greeting", { exact: true })).toBeVisible();
  await expect(viewer.getByText("[redacted]").first()).toBeVisible();
  await expect(viewer.getByText("Tone bot joined the room")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(viewer).toBeHidden();
  expect(errors).toEqual([]);
});

test("stopping a live call from the Sessions page ends it in the playground too", async ({
  page,
  context
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  const sessionId = await startCall(page);

  // An operator stops the call from the Sessions page in another tab.
  const ops = await context.newPage();
  await ops.goto("/sessions");
  await ops.getByPlaceholder(/Search session ID/).fill(sessionId.slice(0, 12));
  const row = ops.getByRole("row").filter({ hasText: sessionId.slice(0, 12) });
  await expect(row).toContainText("active");
  await row.getByRole("button", { name: "Stop", exact: true }).click();
  const confirm = ops.getByRole("dialog", { name: `Stop live session '${sessionId.slice(0, 12)}'?` });
  await confirm.getByRole("button", { name: "Stop Session" }).click();
  await expect(confirm).toBeHidden();
  await expect(row.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0, {
    timeout: 30_000
  });
  await ops.close();

  // The playground notices (LiveKit closes the room) and hangs up on its own.
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByRole("button", { name: "Start & Connect" })).toBeVisible();
  await expect(
    page.getByText(/Disconnected from LiveKit room|Session ended by the agent or control plane/).first()
  ).toBeVisible();
  expect(errors).toEqual([]);
});

test("when the agent finishes on its own, the playground leaves the empty room", async ({
  page
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  const sessionId = await startCall(page, QUICK);
  // The bot never joins and exits after ~1 s; the room stays open, so only the session
  // status says the call is over. The page must not keep showing "Live".
  await expect(page.getByText(/Session ended by the agent or control plane \(status: \w+\)/)).toBeVisible({
    timeout: 30_000
  });
  await expect(page.getByText("Standby")).toBeVisible();
  await expect(page.getByText(/^Live · /)).toHaveCount(0);
  const status = (await sessionsFor(page, QUICK)).find((s) => s.sessionId === sessionId)?.status;
  expect(status).not.toBe("active");
  expect(errors).toEqual([]);
});
