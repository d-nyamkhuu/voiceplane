import { expect, test, type Page } from "@playwright/test";
import { ensureAgent, failOnPageErrors, openSection, uniqueName } from "./support";

const NS = "voiceplane-agents";

// LiveKit SIP trunking and dispatch through the SIP page's drawers, against the chart's real
// livekit-sip service; plus the dialout form's client-side checks and the carrier webhook preview.

/** A random US-style E.164 number: LiveKit refuses two inbound trunks with the same number. */
function e164(): string {
  return `+1555${Math.floor(1_000_000 + Math.random() * 8_999_999)}`;
}

async function deleteFromList(page: Page, ariaLabel: string, dialogTitle: string) {
  await page.getByRole("button", { name: ariaLabel }).click();
  const confirm = page.getByRole("dialog", { name: dialogTitle });
  await confirm.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(confirm).toBeHidden();
  await expect(page.getByRole("button", { name: ariaLabel })).toHaveCount(0);
}

test.describe.configure({ mode: "serial" });

test("create and delete an inbound trunk, an outbound trunk and a dispatch rule", async ({ page }) => {
  test.setTimeout(120_000);
  const errors = failOnPageErrors(page);
  const inbound = uniqueName("ui-sip-in");
  const outbound = uniqueName("ui-sip-out");
  const rule = uniqueName("ui-sip-rule");
  const number = e164();
  await page.goto("/");
  const agent = await ensureAgent(page, NS);
  try {
    await openSection(page, "SIP & Telephony");

    // Inbound trunk.
    await page.getByRole("button", { name: "Inbound Trunk", exact: true }).click();
    const inDrawer = page.getByRole("dialog", { name: "Add Inbound SIP Trunk" });
    await inDrawer.getByLabel("Trunk Name").fill(inbound);
    await inDrawer.getByLabel(/Inbound Phone Numbers/).fill(number);
    await inDrawer.getByLabel(/Allowed Carrier CIDRs/).fill("192.0.2.0/24");
    await inDrawer.getByRole("button", { name: "Create Inbound Trunk" }).click();
    await expect(page.getByText("Created LiveKit SIP inbound trunk")).toBeVisible();
    await expect(inDrawer).toBeHidden();
    const inRow = page.locator("div").filter({ hasText: inbound }).filter({
      has: page.getByRole("button", { name: `Delete SIP trunk ${inbound}` })
    }).last();
    await expect(inRow).toContainText(number);
    await expect(inRow).toContainText("192.0.2.0/24");
    await expect(page.getByText(/Inbound SIP Trunks \([1-9]\d*\)/)).toBeVisible();

    // Outbound trunk.
    await page.getByRole("button", { name: "Outbound Trunk", exact: true }).click();
    const outDrawer = page.getByRole("dialog", { name: "Add Outbound SIP Trunk" });
    await outDrawer.getByLabel("Trunk Name").fill(outbound);
    await outDrawer.getByLabel("SIP Termination Address").fill("pbx.example.test");
    await outDrawer.getByLabel(/Outbound Caller ID Numbers/).fill(e164());
    await outDrawer.getByRole("button", { name: /Create Outbound Trunk/ }).click();
    await expect(page.getByText("Created LiveKit SIP outbound trunk")).toBeVisible();
    await expect(outDrawer).toBeHidden();
    await expect(page.getByRole("button", { name: `Delete outbound SIP trunk ${outbound}` })).toBeVisible();

    // Dispatch rule routed to the target agent.
    await page.getByRole("button", { name: "Dispatch Rule", exact: true }).click();
    const ruleDrawer = page.getByRole("dialog", { name: "Add SIP Dispatch Rule" });
    await ruleDrawer.getByLabel("Rule Name").fill(rule);
    await ruleDrawer.getByLabel("Room Prefix").fill("ui-sip-");
    const target = ruleDrawer.getByLabel(/Target Agent/);
    const targetValue = await target
      .locator("option")
      .evaluateAll(
        (opts, agentName) =>
          (opts as HTMLOptionElement[]).find((o) => o.textContent?.includes(agentName))?.value ?? "",
        agent.name
      );
    expect(targetValue).not.toBe("");
    await target.selectOption(targetValue);
    await ruleDrawer.getByRole("button", { name: "Create Rule" }).click();
    await expect(page.getByText("Created LiveKit SIP dispatch rule")).toBeVisible();
    await expect(ruleDrawer).toBeHidden();
    await expect(page.getByRole("button", { name: `Delete dispatch rule ${rule}` })).toBeVisible();

    // Survives a reload (it lives in LiveKit, not just in page state), then delete all three.
    await page.reload();
    await deleteFromList(page, `Delete dispatch rule ${rule}`, `Delete dispatch rule '${rule}'?`);
    await deleteFromList(page, `Delete outbound SIP trunk ${outbound}`, `Delete outbound SIP trunk '${outbound}'?`);
    await deleteFromList(page, `Delete SIP trunk ${inbound}`, `Delete inbound SIP trunk '${inbound}'?`);
    await page.reload();
    await expect(page.getByText(inbound)).toHaveCount(0);
  } finally {
    await agent.cleanup();
  }
  expect(errors).toEqual([]);
});

test("the dialout form checks its context JSON before dialing", async ({ page }) => {
  await page.goto("/");
  const agent = await ensureAgent(page, NS);
  try {
    await openSection(page, "SIP & Telephony");
    await page.getByRole("button", { name: "Place Outbound Call" }).click();
    const drawer = page.getByRole("dialog", { name: "Place Outbound Call (Dialout)" });
    await expect(drawer.getByLabel("Voice Agent")).toHaveValue(/.+/);
    await drawer.getByLabel("Destination Number / SIP URI").fill("+15551234567");
    const context = drawer.getByLabel(/Custom Session Context JSON/);

    await context.fill('["not", "an", "object"]');
    await drawer.getByRole("button", { name: "Start Outbound Call" }).click();
    await expect(drawer.getByText("Context body must be a JSON object.")).toBeVisible();

    await context.fill('{"campaign": ');
    await drawer.getByRole("button", { name: "Start Outbound Call" }).click();
    await expect(drawer.locator(".bg-rose-50")).toContainText(/JSON|Unexpected|Expected/);
    await expect(drawer).toBeVisible();
    await drawer.getByRole("button", { name: "Cancel" }).click();
    await expect(drawer).toBeHidden();
  } finally {
    await agent.cleanup();
  }
});

test("preview the Twilio webhook response: a stream URL with a single-use token, never the secret", async ({
  page
}) => {
  await page.goto("/");
  const agent = await ensureAgent(page, NS);
  try {
    await openSection(page, "SIP & Telephony");
    const twilio = page.getByRole("row").filter({ hasText: "TwiML XML" });
    await twilio.getByRole("button", { name: /Preview/ }).click();
    await expect(page.getByText(/Live Webhook Payload/)).toBeVisible();
    const payload = page.locator("pre").filter({ hasText: "<Response>" });
    await expect(payload).toContainText(/<Stream url="wss?:\/\/[^"]+\/ws\/twilio\?/);
    const xml = (await payload.textContent()) ?? "";
    expect(xml).toMatch(/token=[A-Za-z0-9._~-]{16,}/);
    expect(xml).not.toContain("VOICEPLANE_TELEPHONY_AUTH_SECRET");
    await page.getByRole("button", { name: "Dismiss" }).last().click();
    await expect(page.getByText(/Live Webhook Payload/)).toHaveCount(0);
  } finally {
    await agent.cleanup();
  }
});
