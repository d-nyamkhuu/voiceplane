import { expect, test } from "@playwright/test";
import { apiFromPage, failOnPageErrors, loginThroughForm, openSection, uniqueName } from "./support";

interface UserJson {
  id: string;
  email: string;
  role: string;
  allowedNamespaces: string[];
}

interface ScimTokenJson {
  id: string;
  name: string;
  isRevoked: boolean;
  allowedNamespaces?: string[];
}

test("add a scoped team member who can sign in, then delete them", async ({ page, browser }) => {
  const errors = failOnPageErrors(page);
  const email = `${uniqueName("ui-e2e")}@acme.example`;
  const password = "Ui-E2e-Passw0rd!";
  await page.goto("/");
  await openSection(page, "Users & RBAC");

  try {
    await page.getByRole("button", { name: "Add Team Member" }).click();
    const modal = page.getByRole("dialog", { name: "Add Team Member" });
    await modal.getByLabel("Email address").fill(email);
    await modal.getByLabel("Full Name").fill("UI E2E Operator");
    await modal.getByLabel(/Initial Password/).fill(password);
    await modal.getByRole("button", { name: "Create Member" }).click();
    await expect(modal).toBeHidden();
    await expect(page.getByRole("row").filter({ hasText: email })).toBeVisible();

    const users = await apiFromPage<UserJson[]>(page, "GET", "/v1/admin/users");
    const created = users.json?.find((u) => u.email === email);
    expect(created?.role).toBe("operator");
    expect(created?.allowedNamespaces).not.toContain("*");

    // The new member signs in through the form in a fresh browser context and sees only
    // the sections an operator is allowed to use.
    const ctx = await browser.newContext({ storageState: { cookies: [], origins: [] } });
    const member = await ctx.newPage();
    await loginThroughForm(member, email, password);
    await expect(member.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
    const nav = member.getByRole("navigation");
    await expect(nav.getByRole("button", { name: "Agents & Pools", exact: true })).toBeVisible();
    await expect(nav.getByRole("button", { name: "Audit Logs", exact: true })).toHaveCount(0);
    await expect(nav.getByRole("button", { name: "Users & RBAC", exact: true })).toHaveCount(0);
    await ctx.close();

    await page.getByRole("button", { name: `Delete user ${email}` }).click();
    const confirm = page.getByRole("dialog", { name: `Delete user '${email}'?` });
    await confirm.getByRole("button", { name: "Delete User" }).click();
    await expect(page.getByRole("row").filter({ hasText: email })).toHaveCount(0);
  } finally {
    const users = await apiFromPage<UserJson[]>(page, "GET", "/v1/admin/users");
    const leftover = users.json?.find((u) => u.email === email);
    if (leftover) await apiFromPage(page, "DELETE", `/v1/admin/users/${leftover.id}`);
  }
  expect(errors).toEqual([]);
});

test("generate a tenant-scoped SCIM token, see its scope, then revoke it", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const tokenName = uniqueName("ui-e2e-scim");
  let tokenId: string | undefined;
  await page.goto("/");
  await openSection(page, "Users & RBAC");
  await page.getByRole("button", { name: "SSO & SCIM" }).click();

  try {
    await page.getByRole("button", { name: "Generate SCIM Token" }).click();
    const modal = page.getByRole("dialog", { name: "Generate SCIM 2.0 Bearer Token" });
    await modal.getByLabel("Token Name").fill(tokenName);
    // Scoped to the active organization by default, never cluster-wide.
    await expect(modal.getByText("voiceplane-agents", { exact: true })).toBeVisible();
    await expect(modal.getByText("* (all)", { exact: true })).toHaveCount(0);
    await modal.getByRole("button", { name: "Generate Token" }).click();

    const secret = page.getByRole("dialog", { name: "SCIM Bearer Token Created" });
    await expect(secret).toBeVisible();
    const plaintext = (await secret.locator("code").first().textContent())?.trim() ?? "";
    expect(plaintext).toMatch(/^scim_/);
    await secret.getByRole("button", { name: "I've saved this secret" }).click();

    const row = page.getByRole("row").filter({ hasText: tokenName });
    await expect(row).toContainText("voiceplane-agents");
    await expect(row).not.toContainText("* (all organizations)");

    const tokens = await apiFromPage<ScimTokenJson[]>(page, "GET", "/v1/admin/scim-tokens");
    const created = tokens.json?.find((t) => t.name === tokenName);
    tokenId = created?.id;
    expect(created?.allowedNamespaces).toEqual(["voiceplane-agents"]);

    // The token works against /scim/v2 until it is revoked.
    const ok = await page.request.get("/scim/v2/Users", {
      headers: { Authorization: `Bearer ${plaintext}` }
    });
    expect(ok.status()).toBe(200);

    await row.getByRole("button", { name: "Revoke" }).click();
    const confirm = page.getByRole("dialog", { name: `Revoke SCIM token '${tokenName}'?` });
    await confirm.getByRole("button", { name: "Revoke Token" }).click();
    await expect(row).toContainText("Revoked");

    const denied = await page.request.get("/scim/v2/Users", {
      headers: { Authorization: `Bearer ${plaintext}` }
    });
    expect(denied.status()).toBe(401);
  } finally {
    if (tokenId) await apiFromPage(page, "DELETE", `/v1/admin/scim-tokens/${tokenId}`);
  }
  expect(errors).toEqual([]);
});
