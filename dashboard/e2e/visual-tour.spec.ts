import { expect, test, type Page } from "@playwright/test";
import { openSection } from "./support";

// Opt-in screenshot tour for reviewing the rendered UI by eye (not a pixel-diff gate: the pages
// show live cluster data). Run: VOICEPLANE_UI_TOUR=1 make kind-e2e-ui -- visual-tour
// Screenshots land in dashboard/e2e/.screenshots/.
test.skip(!process.env.VOICEPLANE_UI_TOUR, "set VOICEPLANE_UI_TOUR=1 to capture screenshots");

const DIR = "e2e/.screenshots";

const SECTIONS: Array<[string, string]> = [
  ["Overview", "Overview"],
  ["Sessions", "Sessions & Voice Telemetry"],
  ["Audit Logs", "Audit Logs"],
  ["Agents & Pools", "Agents & Pools"],
  ["Voice Playground", "Voice Playground"],
  ["AI Providers & Secrets", "AI Providers & Secrets"],
  ["Webhooks", "Signed Event Webhooks"],
  ["SIP & Telephony", "SIP & Telephony"],
  ["Organizations", "Organizations"],
  ["API Keys", "API Keys"],
  ["Users & RBAC", "Users & RBAC"]
];

function slug(s: string): string {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}

async function shoot(page: Page, name: string, fullPage = true) {
  // Let data fetches and transitions settle so the shot shows the loaded state.
  await page.waitForLoadState("networkidle").catch(() => {});
  await page.waitForTimeout(400);
  await page.screenshot({ path: `${DIR}/${name}.png`, fullPage });
}

for (const [width, height, tag] of [
  [1440, 900, "desktop"],
  [390, 844, "mobile"]
] as const) {
  test(`tour: every section (${tag})`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await page.goto("/");
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    for (const [label, heading] of SECTIONS) {
      if (tag === "mobile") {
        await page.goto(`/${slugToPath(label)}`);
        await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
      } else {
        await openSection(page, label, heading);
      }
      await shoot(page, `${tag}-${slug(label)}`);
    }
  });
}

function slugToPath(label: string): string {
  const map: Record<string, string> = {
    Overview: "overview",
    Sessions: "sessions",
    "Audit Logs": "audit",
    "Agents & Pools": "agents",
    "Voice Playground": "playground",
    "AI Providers & Secrets": "secrets",
    Webhooks: "webhooks",
    "SIP & Telephony": "sip",
    Organizations: "organizations",
    "API Keys": "apikeys",
    "Users & RBAC": "users"
  };
  return map[label];
}

test("tour: deploy drawer transports tab with allowlist errors", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/agents");
  await page.getByRole("button", { name: "Deploy Agent" }).first().click();
  const drawer = page.getByRole("dialog", { name: "Deploy New Agent" });
  await shoot(page, "dialog-deploy-general", false);
  await drawer.getByRole("button", { name: "Transports" }).click();
  await shoot(page, "dialog-deploy-transports-empty", false);
  const allowlist = drawer.getByLabel(/Call transfer allowlist/);
  await allowlist.fill("+1800555*\nsip:support@pbx.example.com\n*\nhttp://evil.example");
  await allowlist.scrollIntoViewIfNeeded();
  await shoot(page, "dialog-deploy-transports-errors", false);
  await drawer.getByRole("button", { name: "Deploy Agent" }).click();
  await expect(drawer.getByText(/^Transfer allowlist:/)).toBeVisible();
  await drawer.getByText(/^Transfer allowlist:/).scrollIntoViewIfNeeded();
  await shoot(page, "dialog-deploy-submit-error", false);
});

test("tour: SCIM token modal, token table and add-member modal", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/users");
  await shoot(page, "users-members");
  await page.getByRole("button", { name: "Add Team Member" }).click();
  await expect(page.getByRole("dialog", { name: "Add Team Member" })).toBeVisible();
  await shoot(page, "dialog-add-member", false);
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "SSO & SCIM" }).click();
  await shoot(page, "users-sso-scim");
  await page.getByRole("button", { name: "Generate SCIM Token" }).click();
  await expect(page.getByRole("dialog", { name: "Generate SCIM 2.0 Bearer Token" })).toBeVisible();
  await shoot(page, "dialog-scim-token", false);
});

test.describe("signed out", () => {
  test.use({ storageState: { cookies: [], origins: [] } });
  for (const [width, height, tag] of [
    [1440, 900, "desktop"],
    [390, 844, "mobile"]
  ] as const) {
    test(`tour: login page (${tag})`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await page.goto("/");
      await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
      await shoot(page, `${tag}-login`);
    });
  }
});
