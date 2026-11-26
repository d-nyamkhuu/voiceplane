import { expect, test } from "@playwright/test";
import { failOnPageErrors, openSection } from "./support";

// Every sidebar entry a system admin sees, with the URL segment and the page heading.
const SECTIONS: Array<{ label: string; path: string; heading: string }> = [
  { label: "Overview", path: "/overview", heading: "Overview" },
  { label: "Sessions", path: "/sessions", heading: "Sessions & Voice Telemetry" },
  { label: "Audit Logs", path: "/audit", heading: "Audit Logs" },
  { label: "Agents & Pools", path: "/agents", heading: "Agents & Pools" },
  { label: "Voice Playground", path: "/playground", heading: "Voice Playground" },
  { label: "AI Providers & Secrets", path: "/secrets", heading: "AI Providers & Secrets" },
  { label: "Webhooks", path: "/webhooks", heading: "Signed Event Webhooks" },
  { label: "SIP & Telephony", path: "/sip", heading: "SIP & Telephony" },
  { label: "Organizations", path: "/organizations", heading: "Organizations" },
  { label: "API Keys", path: "/apikeys", heading: "API Keys" },
  { label: "Users & RBAC", path: "/users", heading: "Users & RBAC" }
];

test("every sidebar section opens, updates the URL and renders without errors", async ({
  page
}) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  for (const s of SECTIONS) {
    await openSection(page, s.label, s.heading);
    await expect(page).toHaveURL(new RegExp(`${s.path}(\\?|$)`));
    await expect(
      page.getByRole("navigation").getByRole("button", { name: s.label, exact: true })
    ).toHaveAttribute("aria-current", "page");
    // The error boundary's fallback must never show.
    await expect(page.getByText("Something went wrong")).toHaveCount(0);
  }
  expect(errors).toEqual([]);
});

test("deep links and browser history land on the right page", async ({ page }) => {
  const webhooks = page.getByRole("heading", { level: 1, name: "Signed Event Webhooks" });
  await page.goto("/webhooks");
  await expect(webhooks).toBeVisible();
  await page.reload();
  await expect(webhooks).toBeVisible();

  await openSection(page, "API Keys");
  await page.goBack();
  await expect(webhooks).toBeVisible();
  await page.goForward();
  await expect(page.getByRole("heading", { level: 1, name: "API Keys" })).toBeVisible();

  // Unknown paths fall back to the overview instead of a blank page.
  await page.goto("/definitely-not-a-page");
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
});
