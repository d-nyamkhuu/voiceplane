import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import {
  ADMIN_EMAIL,
  apiFromPage,
  ensureAgent,
  failOnPageErrors,
  openSection,
  uniqueName
} from "./support";

const NS = "voiceplane-agents";

test("the command palette jumps to a page from the keyboard", async ({ page }) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  await page.keyboard.press("Control+k");
  const palette = page.getByRole("dialog", { name: "Command Palette" });
  await expect(palette).toBeVisible();
  await palette.getByLabel("Search pages, agents, actions and organizations").fill("webhooks");
  await expect(palette.getByText(/^\d+ results?$/)).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(palette).toBeHidden();
  await expect(page.getByRole("heading", { level: 1, name: "Signed Event Webhooks" })).toBeVisible();

  // Opened from the sidebar button too; Escape closes it without navigating.
  await page.getByRole("button", { name: "Open command palette" }).click();
  await expect(palette).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(palette).toBeHidden();
  await expect(page.getByRole("heading", { level: 1, name: "Signed Event Webhooks" })).toBeVisible();
  expect(errors).toEqual([]);
});

test("switching to All Organizations is read-only, and switching back restores actions", async ({
  page
}) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  const agent = await ensureAgent(page, NS);
  try {
    await openSection(page, "Agents & Pools");
    const deployBtn = page.getByRole("button", { name: "Deploy Agent" }).first();
    await expect(deployBtn).toBeVisible();

    const switcher = page.getByLabel("Select Organization");
    await switcher.selectOption("*");
    await expect(page.getByText("Cluster-wide view enabled")).toBeVisible();
    await expect(page).toHaveURL(/[?&]org=(\*|%2A)/);
    await expect(page.getByRole("row").filter({ hasText: agent.name })).toBeVisible();
    // New deployments need a concrete organization; existing agents stay manageable.
    await expect(page.getByText(/Cluster-wide read-only view/)).toBeVisible();
    await expect(deployBtn).toBeDisabled();
    // Every tenant's data loads (one unreadable namespace once turned this into a 500).
    await expect(page.getByText(/Gateway notice/)).toHaveCount(0);

    await switcher.selectOption(NS);
    await expect(page.getByText(`Switched to ${NS}`)).toBeVisible();
    await expect(deployBtn).toBeEnabled();
  } finally {
    await agent.cleanup();
  }
  expect(errors).toEqual([]);
});

test.describe("on a phone-sized screen", () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test("the navigation menu opens, navigates, and closes", async ({ page }) => {
    const errors = failOnPageErrors(page);
    await page.goto("/");
    const menu = page.getByRole("dialog", { name: "Navigation menu" });
    await expect(menu).toHaveCount(0);
    await page.getByRole("button", { name: "Open navigation menu" }).click();
    await expect(menu).toBeVisible();
    await menu.getByRole("button", { name: "Sessions", exact: true }).click();
    await expect(menu).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 1, name: "Sessions & Voice Telemetry" })).toBeVisible();

    // Escape and the close button both dismiss it.
    await page.getByRole("button", { name: "Open navigation menu" }).click();
    await expect(menu).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(menu).toHaveCount(0);
    await page.getByRole("button", { name: "Open navigation menu" }).click();
    await menu.getByRole("button", { name: "Close navigation" }).click();
    await expect(menu).toHaveCount(0);
    expect(errors).toEqual([]);
  });
});

test("audit logs record what the dashboard did, and filter by action, actor and outcome", async ({
  page
}) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  const email = `${uniqueName("ui-viewer")}@acme.example`;
  const created = await apiFromPage<{ id: string }>(page, "POST", "/v1/admin/users", {
    email,
    name: "Audit Probe",
    password: "Audit-Probe-Passw0rd!",
    role: "viewer",
    allowedNamespaces: [NS]
  });
  expect(created.status).toBe(200);
  // A failed sign-in for that address (outcome: failure).
  await page.evaluate(async (email) => {
    await fetch("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password: "definitely-wrong-password" })
    });
  }, email);

  try {
    await openSection(page, "Audit Logs");
    await page.getByRole("button", { name: "Refresh", exact: true }).click();

    // Filters are applied server-side after a short debounce.
    const actionCells = page.locator("tbody tr td:nth-child(3)");
    await page.getByLabel("Filter by action").fill("user.create");
    await page.getByLabel("Filter by actor email").fill(ADMIN_EMAIL);
    await expect
      .poll(async () => [...new Set((await actionCells.allTextContents()).map((a) => a.trim()))])
      .toEqual(["user.create"]);
    const createRow = page.getByRole("row").filter({ hasText: email });
    await expect(createRow).toHaveCount(1);
    await expect(createRow).toContainText(/success/i);

    await createRow.getByRole("button", { name: /^Inspect user\.create/ }).click();
    const inspect = page.getByRole("dialog", { name: "Audit Event · user.create" });
    await expect(inspect).toBeVisible();
    await expect(inspect).toContainText(email);
    await page.keyboard.press("Escape");
    await expect(inspect).toBeHidden();

    // Outcome chips: the failed sign-in shows under Denied / Error, not under Success.
    await page.getByLabel("Filter by action").fill("auth.login_failed");
    await page.getByLabel("Filter by actor email").fill("");
    await expect
      .poll(async () => [...new Set((await actionCells.allTextContents()).map((a) => a.trim()))])
      .toEqual(["auth.login_failed"]);
    const failedRow = page.getByRole("row").filter({ hasText: email });
    await page.getByRole("button", { name: "Denied / Error" }).click();
    await expect(page.getByRole("button", { name: "Denied / Error" })).toHaveAttribute("aria-pressed", "true");
    await expect(failedRow.first()).toBeVisible();
    await page.getByRole("button", { name: "Success", exact: true }).click();
    await expect(failedRow).toHaveCount(0);

    // Secret values never reach the audit trail.
    const json = await apiFromPage<unknown>(page, "GET", "/v1/audit-logs?limit=200");
    expect(JSON.stringify(json.json)).not.toContain("Audit-Probe-Passw0rd!");
    expect(JSON.stringify(json.json)).not.toContain("definitely-wrong-password");
  } finally {
    if (created.json?.id) await apiFromPage(page, "DELETE", `/v1/admin/users/${created.json.id}`);
  }
  expect(errors).toEqual([]);
});

test("overview: switch the pod view and dismiss the onboarding checklist for good", async ({ page }) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

  const table = page.getByRole("button", { name: "Table view" });
  const cards = page.getByRole("button", { name: "Card view" });
  await table.click();
  await expect(table).toHaveAttribute("aria-pressed", "true");
  await expect(cards).toHaveAttribute("aria-pressed", "false");
  await cards.click();
  await expect(cards).toHaveAttribute("aria-pressed", "true");

  const checklist = page.getByText(/^Get Started \(\d\/\d completed\)$/);
  if (await checklist.isVisible()) {
    await page.getByRole("button", { name: "Dismiss checklist" }).click();
    await expect(checklist).toHaveCount(0);
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    await expect(checklist).toHaveCount(0);
  }
  expect(errors).toEqual([]);
});

test("a server-side refusal is shown in the dialog, which stays open", async ({ page }) => {
  const errors = failOnPageErrors(page);
  await page.goto("/");
  await openSection(page, "Organizations");
  await page.getByRole("button", { name: "Create Organization" }).first().click();
  const create = page.getByRole("dialog", { name: "Create Organization" });
  await create.getByLabel("Organization Slug").fill(uniqueName("ui-org"));
  await create.getByLabel("Kubernetes Namespace").fill("kube-system");
  await create.getByRole("button", { name: "Create Organization" }).click();
  await expect(create.locator(".bg-rose-50, [role=alert]").first()).toContainText(/kube-system|reserved|system/i);
  await expect(create).toBeVisible();
  const projects = await apiFromPage<Array<{ namespace: string }>>(page, "GET", "/v1/projects");
  expect(projects.json?.some((p) => p.namespace === "kube-system")).toBe(false);
  expect(errors).toEqual([]);
});

test("audit logs export downloads valid JSON and CSV files", async ({ page }) => {
  const errors = failOnPageErrors(page);
  await page.goto("/audit");
  await expect(page.getByRole("heading", { level: 1, name: "Audit Logs" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Export JSON" })).toBeVisible();

  const [jsonDownload] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Export JSON" }).click()
  ]);
  expect(jsonDownload.suggestedFilename()).toBe("voiceplane-audit-logs.json");
  const jsonPath = await jsonDownload.path();
  expect(jsonPath).toBeTruthy();
  const parsed = JSON.parse(readFileSync(jsonPath!, "utf-8")) as Array<{
    action?: string;
    actorEmail?: string;
  }>;
  expect(Array.isArray(parsed)).toBe(true);
  expect(parsed.length).toBeGreaterThan(0);
  expect(parsed[0].action).toBeTruthy();

  const [csvDownload] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Export CSV" }).click()
  ]);
  expect(csvDownload.suggestedFilename()).toBe("voiceplane-audit-logs.csv");
  const csvPath = await csvDownload.path();
  expect(csvPath).toBeTruthy();
  const csvLines = readFileSync(csvPath!, "utf-8").trim().split(/\r?\n/);
  expect(csvLines.length).toBeGreaterThan(1);
  expect(csvLines[0].toLowerCase()).toContain("action");

  expect(errors).toEqual([]);
});
