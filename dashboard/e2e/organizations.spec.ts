import { expect, test } from "@playwright/test";
import { apiFromPage, failOnPageErrors, openSection, uniqueName } from "./support";

interface SecretSummary {
  name: string;
  keys: string[];
}

// S3: deleting an organization decommissions its tenant data, so the same namespace can be
// registered again without inheriting the previous tenant's secrets.
test("create an organization, add a secret in it, delete it, and re-register the namespace", async ({
  page
}) => {
  test.setTimeout(180_000);
  const errors = failOnPageErrors(page);
  const slug = uniqueName("ui-org");
  const ns = `voiceplane-${slug}`;
  await page.goto("/");
  await openSection(page, "Organizations");

  try {
    await page.getByRole("button", { name: "Create Organization" }).first().click();
    const create = page.getByRole("dialog", { name: "Create Organization" });
    await create.getByLabel("Organization Slug").fill(slug);
    await create.getByLabel("Kubernetes Namespace").fill(ns);
    await create.getByLabel("Description (optional)").fill("Playwright tenant");
    await create.getByRole("button", { name: "Create Organization" }).click();
    await expect(create).toBeHidden({ timeout: 30_000 });
    await expect(page.getByText(ns, { exact: true }).first()).toBeVisible();

    // Work inside the new organization: add a provider secret set there.
    await page.goto(`/secrets?org=${encodeURIComponent(ns)}`);
    await expect(page.getByRole("heading", { level: 1, name: "AI Providers & Secrets" })).toBeVisible();
    await page.getByRole("button", { name: "New Secret Set" }).click();
    const drawer = page.getByRole("dialog", { name: "Create Secret Set" });
    await expect(drawer.getByText(`Namespace: ${ns}`)).toBeVisible();
    await drawer.getByLabel("Secret Set Name").fill("tenant-keys");
    await drawer.getByLabel("Key value").first().fill("sk-tenant-secret-value");
    await drawer.getByRole("button", { name: "Save Secret Set" }).click();
    await expect(drawer).toBeHidden();
    const before = await apiFromPage<SecretSummary[]>(page, "GET", `/v1/secrets?namespace=${ns}`);
    expect(before.json?.map((s) => s.name)).toContain("tenant-keys");

    // Delete the organization through its confirm dialog.
    await page.goto("/organizations");
    await page.getByRole("button", { name: `Delete organization ${slug}` }).click();
    const confirm = page.getByRole("dialog", { name: `Remove organization '${slug}'?` });
    await confirm.getByRole("button", { name: "Remove Organization" }).click();
    await expect(page.getByRole("button", { name: `Delete organization ${slug}` })).toHaveCount(0, {
      timeout: 30_000
    });
    // The namespace Voiceplane created goes with the organization.
    await expect(page.getByText(`Namespace ${ns} is being deleted.`)).toBeVisible();

    // Re-registering the namespace works once Kubernetes has finished removing it (until then
    // the dialog says it is still being deleted), and the new organization starts empty.
    await page.getByRole("button", { name: "Create Organization" }).first().click();
    const again = page.getByRole("dialog", { name: "Create Organization" });
    await again.getByLabel("Organization Slug").fill(slug);
    await again.getByLabel("Kubernetes Namespace").fill(ns);
    await expect(async () => {
      await again.getByRole("button", { name: "Create Organization" }).click();
      await expect(again).toBeHidden({ timeout: 5_000 });
    }).toPass({ timeout: 120_000, intervals: [2_000] });
    const after = await apiFromPage<SecretSummary[]>(page, "GET", `/v1/secrets?namespace=${ns}`);
    expect(after.json?.map((s) => s.name) ?? []).not.toContain("tenant-keys");
  } finally {
    const projects = await apiFromPage<Array<{ id: string; namespace: string }>>(
      page,
      "GET",
      "/v1/projects"
    );
    const leftover = projects.json?.find((p) => p.namespace === ns);
    if (leftover) await apiFromPage(page, "DELETE", `/v1/projects/${leftover.id}`);
  }
  expect(errors).toEqual([]);
});

interface OrgQuotaJson {
  namespace: string;
  maxConcurrentSessions: number | null;
  maxMonthlyMinutes: number | null;
  maxMonthlySessions: number | null;
  maxAgents: number | null;
}

test("edit organization usage quotas through the quotas modal and persist caps", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const ns = "voiceplane-agents";
  await page.goto("/organizations");
  await expect(page.getByRole("heading", { level: 1, name: "Organizations" })).toBeVisible();

  const before = (await apiFromPage<OrgQuotaJson>(page, "GET", `/v1/quotas/${ns}`)).json;

  try {
    const defaultCard = page
      .locator("div.rounded-xl")
      .filter({ hasText: ns })
      .filter({ has: page.getByRole("button", { name: "Edit" }) })
      .first();
    await defaultCard.getByRole("button", { name: "Edit" }).click();

    const modal = page.getByRole("dialog", { name: "Usage Quotas · default" });
    await expect(modal).toBeVisible();
    await modal.getByLabel("Max Concurrent Sessions").fill("15");
    await modal.getByLabel("Max Agents").fill("8");
    await modal.getByLabel("Monthly Call Minutes").fill("600");
    await modal.getByLabel("Monthly Sessions").fill("250");
    await modal.getByRole("button", { name: "Save Quotas" }).click();
    await expect(modal).toBeHidden({ timeout: 20_000 });
    await expect(page.getByText("Updated quotas for 'default'")).toBeVisible();

    const updated = (await apiFromPage<OrgQuotaJson>(page, "GET", `/v1/quotas/${ns}`)).json;
    expect(updated?.maxConcurrentSessions).toBe(15);
    expect(updated?.maxAgents).toBe(8);
    expect(updated?.maxMonthlyMinutes).toBe(600);
    expect(updated?.maxMonthlySessions).toBe(250);
  } finally {
    await apiFromPage(page, "PUT", `/v1/quotas/${ns}`, {
      maxConcurrentSessions: before?.maxConcurrentSessions ?? null,
      maxMonthlyMinutes: before?.maxMonthlyMinutes ?? null,
      maxMonthlySessions: before?.maxMonthlySessions ?? null,
      maxAgents: before?.maxAgents ?? null
    });
  }
  expect(errors).toEqual([]);
});
