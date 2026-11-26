import { expect, test } from "@playwright/test";
import { failOnPageErrors, openSection, uniqueName } from "./support";

test("create a private operator key, use it against the API, then revoke it", async ({
  page
}) => {
  const errors = failOnPageErrors(page);
  const label = uniqueName("ui-key");
  await page.goto("/");
  await openSection(page, "API Keys");

  await page.getByRole("button", { name: "Create API Key" }).first().click();
  const dialog = page.getByRole("dialog", { name: "Create API Key" });
  await dialog.getByLabel("Key Label").fill(label);
  await dialog.getByText("Private Key · sk_").click();
  await dialog.getByText("Viewer", { exact: true }).click();
  await expect(dialog.getByText("voiceplane-agents", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "Generate Key" }).click();

  const secret = page.getByRole("dialog", { name: new RegExp(`API Key '${label}'`) });
  await expect(secret).toBeVisible();
  const key = ((await secret.locator("code").first().textContent()) ?? "").trim();
  expect(key).toMatch(/^sk_/);
  await secret.getByRole("button", { name: "I've saved this secret" }).click();

  const row = page.getByRole("row").filter({ hasText: label });
  await expect(row).toContainText("viewer");
  await expect(row).toContainText("voiceplane-agents");
  // The table only ever shows the prefix, never the full key.
  await expect(page.getByText(key)).toHaveCount(0);

  const auth = { Authorization: `Bearer ${key}` };
  const read = await page.request.get("/v1/agents?namespace=voiceplane-agents", { headers: auth });
  expect(read.status()).toBe(200);
  // A viewer key cannot change anything, and cannot leave its organization.
  const write = await page.request.delete("/v1/agents/does-not-matter?namespace=voiceplane-agents", {
    headers: auth
  });
  expect(write.status()).toBe(403);
  const other = await page.request.get("/v1/agents?namespace=kube-system", { headers: auth });
  expect([403, 404]).toContain(other.status());

  await row.getByRole("button", { name: "Revoke" }).click();
  const confirm = page.getByRole("dialog", { name: `Revoke API key '${label}'?` });
  await confirm.getByRole("button", { name: "Revoke Key" }).click();
  await expect(confirm).toBeHidden();
  await expect
    .poll(async () => (await page.request.get("/v1/agents?namespace=voiceplane-agents", { headers: auth })).status())
    .toBe(401);
  expect(errors).toEqual([]);
});
