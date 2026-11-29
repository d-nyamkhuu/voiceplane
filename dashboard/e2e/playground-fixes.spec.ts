import { expect, test, type Page } from "@playwright/test";
import { ADMIN_STATE } from "../playwright.config";
import { WS_SINK_BOT } from "./bots";
import { apiFromPage, failOnPageErrors, uniqueName } from "./support";

// Browser checks for the 2026-11-27 Playground fixes:
//   UI-2  a second mic enable (or a hang-up) while getUserMedia is pending never leaks a live
//         microphone track;
//   UI-3  the page detects the end of its own call by reading that one session by id;
//   UI-6  telephony Connect stays disabled until the carrier socket opens, so a second click
//         cannot claim a second pod.
const NS = "voiceplane-agents";
const AGENT = uniqueName("ui-wsfix");
// Marks the requests this spec sends itself through the page, so request checks can skip them.
const PROBE = "e2eProbe=1";

test.use({
  permissions: ["microphone"],
  launchOptions: {
    args: [
      "--use-fake-ui-for-media-stream",
      "--use-fake-device-for-media-stream",
    ],
  },
});
test.describe.configure({ mode: "serial" });

interface SessionJson {
  sessionId: string;
  status: string;
}

// Slow getUserMedia down (so a second enable or a hang-up lands while it is pending), record
// every stream it hands out, and count the carrier sockets the page opens. Optionally delay the
// carrier socket's open event to widen the window between Connect and "connected".
async function instrument(
  page: Page,
  opts: { delayCarrierOpenMs?: number } = {},
) {
  await page.addInitScript((delayOpen: number) => {
    const w = window as unknown as {
      __micStreams: MediaStream[];
      __carrierSockets: number;
    };
    w.__micStreams = [];
    w.__carrierSockets = 0;
    const md = navigator.mediaDevices;
    const orig = md.getUserMedia.bind(md);
    md.getUserMedia = async (c?: MediaStreamConstraints) => {
      await new Promise((r) => setTimeout(r, 1500));
      const s = await orig(c);
      w.__micStreams.push(s);
      return s;
    };
    const Native = window.WebSocket;
    class Instrumented extends Native {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        const carrier =
          /\/ws\/(twilio|telnyx|plivo|exotel|vonage|jambonz|genesys)\b/.test(
            String(url),
          );
        if (carrier) w.__carrierSockets += 1;
        if (carrier && delayOpen > 0) {
          const desc = Object.getOwnPropertyDescriptor(
            Native.prototype,
            "onopen",
          )!;
          Object.defineProperty(this, "onopen", {
            configurable: true,
            get: () => desc.get!.call(this),
            set: (fn: ((ev: Event) => void) | null) => {
              desc.set!.call(
                this,
                fn
                  ? (ev: Event) =>
                      setTimeout(() => fn.call(this, ev), delayOpen)
                  : null,
              );
            },
          });
        }
      }
    }
    window.WebSocket = Instrumented as unknown as typeof WebSocket;
  }, opts.delayCarrierOpenMs ?? 0);
}

async function liveMicTracks(page: Page): Promise<number> {
  return page.evaluate(
    () =>
      (window as unknown as { __micStreams: MediaStream[] }).__micStreams
        .flatMap((s) => s.getTracks())
        .filter((t) => t.readyState === "live").length,
  );
}

async function sessionsFor(page: Page): Promise<SessionJson[]> {
  const r = await apiFromPage<SessionJson[]>(
    page,
    "GET",
    `/v1/sessions?namespace=${NS}&agent=${AGENT}&limit=25&${PROBE}`,
  );
  return r.json ?? [];
}

async function openPlayground(page: Page, mode: "WS" | "PSTN") {
  await page.goto("/playground");
  await expect
    .poll(
      async () => {
        const r = await apiFromPage<
          Array<{ name: string; counts: { warm: number } }>
        >(page, "GET", `/v1/agents?namespace=${NS}`);
        return r.json?.find((a) => a.name === AGENT)?.counts.warm ?? 0;
      },
      {
        timeout: 150_000,
        intervals: [2_000],
        message: `waiting for a warm ${AGENT} pod`,
      },
    )
    .toBeGreaterThan(0);
  await page.reload();
  const select = page.getByLabel("Target Agent");
  await expect(select.locator(`option[value="${AGENT}"]`)).toHaveCount(1);
  await select.selectOption(AGENT);
  await page.getByRole("button", { name: mode, exact: true }).click();
}

async function waitForNoActiveSession(page: Page) {
  await expect
    .poll(
      async () =>
        (await sessionsFor(page)).filter((s) => s.status === "active").length,
      {
        timeout: 60_000,
        intervals: [2_000],
      },
    )
    .toBe(0);
}

test.beforeAll(async ({ browser }) => {
  const ctx = await browser.newContext({ storageState: ADMIN_STATE });
  const page = await ctx.newPage();
  await page.goto("/agents");
  const r = await apiFromPage(page, "POST", "/v1/agents", {
    name: AGENT,
    namespace: NS,
    botCode: WS_SINK_BOT,
    spec: {
      image: "voiceplane/runner-base:dev",
      agentProfile: "agent-1x",
      scaling: { minAgents: 1, maxAgents: 3, reusePolicy: "Never" },
      transports: { default: "websocket" },
    },
  });
  expect(r.status, JSON.stringify(r.json)).toBe(200);
  await ctx.close();
});

test.afterAll(async ({ browser }) => {
  const ctx = await browser.newContext({ storageState: ADMIN_STATE });
  const page = await ctx.newPage();
  await page.goto("/agents");
  await apiFromPage(page, "DELETE", `/v1/agents/${AGENT}?namespace=${NS}`);
  await ctx.close();
});

test("UI-2: a second mic enable while the first is pending leaves one live track, none after Hang Up", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  await instrument(page);
  await openPlayground(page, "WS");
  await page.getByRole("button", { name: "Start & Connect" }).click();
  // The auto-enable is now inside the slowed getUserMedia; enable again by hand.
  const enable = page.getByRole("button", { name: "Enable Mic" });
  await expect(enable).toBeVisible({ timeout: 60_000 });
  await enable.click();
  await expect(page.getByRole("button", { name: "Mic On" })).toBeVisible({
    timeout: 15_000,
  });
  await page.waitForTimeout(3_000); // both getUserMedia calls have settled
  const handedOut = await page.evaluate(
    () =>
      (window as unknown as { __micStreams: MediaStream[] }).__micStreams
        .length,
  );
  expect(handedOut).toBeGreaterThanOrEqual(2);
  expect(await liveMicTracks(page)).toBe(1);

  await page.getByRole("button", { name: "Hang Up" }).click();
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(2_000);
  expect(await liveMicTracks(page)).toBe(0);
  await waitForNoActiveSession(page);
  expect(errors).toEqual([]);
});

test("UI-2: hanging up while the mic is still being acquired releases it when it arrives", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  await instrument(page);
  await openPlayground(page, "WS");
  await page.getByRole("button", { name: "Start & Connect" }).click();
  const hangUp = page.getByRole("button", { name: "Hang Up" });
  await expect(page.getByRole("button", { name: "Enable Mic" })).toBeVisible({
    timeout: 60_000,
  });
  await hangUp.click(); // the auto-enable's getUserMedia is still pending
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(3_000);
  expect(await liveMicTracks(page)).toBe(0);
  await waitForNoActiveSession(page);
  expect(errors).toEqual([]);
});

test("UI-3: the page watches its own session by id and hangs up when it is stopped elsewhere", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  const byId: string[] = [];
  const listScans: string[] = [];
  page.on("request", (req) => {
    const u = new URL(req.url());
    if (req.method() !== "GET") return;
    if (
      /^\/v1\/sessions\/[^/]+$/.test(u.pathname) &&
      u.pathname !== "/v1/sessions/analytics"
    ) {
      byId.push(u.pathname.split("/").pop() ?? "");
    }
    if (
      u.pathname === "/v1/sessions" &&
      u.searchParams.get("agent") === AGENT &&
      !u.searchParams.has("e2eProbe")
    ) {
      listScans.push(u.search);
    }
  });
  await instrument(page);
  await openPlayground(page, "WS");
  const before = new Set((await sessionsFor(page)).map((s) => s.sessionId));
  await page.getByRole("button", { name: "Start & Connect" }).click();
  await expect(page.getByRole("button", { name: "Hang Up" })).toBeVisible({
    timeout: 60_000,
  });
  let sessionId = "";
  await expect
    .poll(async () => {
      sessionId =
        (await sessionsFor(page)).find((s) => !before.has(s.sessionId))
          ?.sessionId ?? "";
      return sessionId;
    })
    .toBeTruthy();
  await expect
    .poll(() => byId.filter((id) => id === sessionId).length, {
      timeout: 15_000,
    })
    .toBeGreaterThan(1);
  expect(listScans).toEqual([]); // no scan of the agent's newest sessions any more

  const stop = await apiFromPage(
    page,
    "POST",
    `/v1/sessions/${sessionId}/stop`,
  );
  expect([200, 202, 204]).toContain(stop.status);
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await expect(
    page.getByRole("button", { name: "Start & Connect" }),
  ).toBeVisible();
  await page.waitForTimeout(2_000);
  expect(await liveMicTracks(page)).toBe(0);
  expect(errors).toEqual([]);
});

test("UI-6: telephony Connect stays disabled until the carrier socket opens; a second click claims nothing", async ({
  page,
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  await instrument(page, { delayCarrierOpenMs: 4_000 });
  await openPlayground(page, "PSTN");
  await waitForNoActiveSession(page);
  await page.getByRole("button", { name: "Start & Connect" }).click();
  // Within the delayed open: the button must still say "Claiming Pod..." and be disabled.
  await expect
    .poll(
      () =>
        page.evaluate(
          () =>
            (window as unknown as { __carrierSockets: number })
              .__carrierSockets,
        ),
      { timeout: 30_000 },
    )
    .toBe(1);
  const claiming = page.getByRole("button", { name: "Claiming Pod..." });
  await expect(claiming).toBeDisabled();
  await claiming.click({ force: true }); // a disabled button fires no click
  await page.waitForTimeout(1_000);
  expect(
    await page.getByRole("button", { name: "Start & Connect" }).count(),
  ).toBe(0);
  await expect(page.getByRole("button", { name: "Hang Up" })).toBeVisible({
    timeout: 30_000,
  });
  await page.waitForTimeout(2_000);
  expect(
    await page.evaluate(
      () =>
        (window as unknown as { __carrierSockets: number }).__carrierSockets,
    ),
  ).toBe(1);
  await expect
    .poll(
      async () =>
        (await sessionsFor(page)).filter((s) => s.status === "active").length,
      {
        timeout: 30_000,
      },
    )
    .toBe(1);
  await page.getByRole("button", { name: "Hang Up" }).click();
  await expect(page.getByText("Standby")).toBeVisible({ timeout: 30_000 });
  await page.waitForTimeout(2_000);
  expect(await liveMicTracks(page)).toBe(0);
  await waitForNoActiveSession(page);
  expect(errors).toEqual([]);
});
