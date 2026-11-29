import { expect, test, type Browser, type Page } from "@playwright/test";
import {
  apiFromPage,
  failOnPageErrors,
  loginThroughForm,
  openSection,
  RUNNER_IMAGE,
  uniqueName
} from "./support";

const NS = "voiceplane-agents";

interface UserJson {
  id: string;
  email: string;
  name: string;
  role: string;
  isActive: boolean;
  allowedNamespaces: string[];
}

async function createUser(page: Page, role: string, password: string, namespaces = [NS]) {
  const email = `${uniqueName(`ui-${role}`)}@acme.example`;
  const r = await apiFromPage<UserJson>(page, "POST", "/v1/admin/users", {
    email,
    name: `UI ${role}`,
    password,
    role,
    allowedNamespaces: namespaces
  });
  expect(r.status, JSON.stringify(r.json)).toBe(200);
  return r.json as UserJson;
}

async function userById(page: Page, id: string): Promise<UserJson | undefined> {
  const r = await apiFromPage<UserJson[]>(page, "GET", "/v1/admin/users");
  return r.json?.find((u) => u.id === id);
}

/** Sign in through the form in a fresh context; returns the page (still on the login screen on failure). */
async function signIn(browser: Browser, email: string, password: string) {
  const ctx = await browser.newContext({ storageState: { cookies: [], origins: [] } });
  const page = await ctx.newPage();
  await loginThroughForm(page, email, password);
  return { ctx, page };
}

async function expectSignedIn(page: Page) {
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
}

async function expectRejected(page: Page) {
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toHaveCount(0);
}

test("an admin edits a member: rename, reset password, role, organizations, disable and enable", async ({
  page,
  browser
}) => {
  test.setTimeout(180_000);
  const errors = failOnPageErrors(page);
  await page.goto("/");
  const orgSlug = uniqueName("ui-acl");
  const orgNs = `voiceplane-${orgSlug}`;
  const org = await apiFromPage<{ id: string }>(page, "POST", "/v1/projects", {
    name: orgSlug,
    namespace: orgNs,
    description: "users-admin e2e"
  });
  expect(org.status, JSON.stringify(org.json)).toBe(200);
  const user = await createUser(page, "viewer", "Initial-Passw0rd!");
  // The SPA loads the organization list at start-up; pick up the one created above.
  await page.reload();

  try {
    await openSection(page, "Users & RBAC");
    const row = page.getByRole("row").filter({ hasText: user.email });

    // Search narrows the table; role chips filter it.
    await page.getByLabel("Search team members").fill(user.email);
    await expect(row).toBeVisible();
    await expect(page.getByRole("row")).toHaveCount(2);
    await page.getByRole("button", { name: "Operator", exact: true }).click();
    await expect(page.getByRole("button", { name: "Operator", exact: true })).toHaveAttribute(
      "aria-pressed",
      "true"
    );
    await expect(page.getByText("No team members match this filter")).toBeVisible();
    await page.getByRole("button", { name: "Viewer", exact: true }).click();
    await expect(row).toBeVisible();
    await page.getByRole("button", { name: "All", exact: true }).click();

    // Rename and reset the password.
    await row.getByRole("button", { name: `Edit or reset password for ${user.name}` }).click();
    const edit = page.getByRole("dialog", { name: "Edit Member / Reset Password" });
    await edit.getByLabel("Full Name").fill("Renamed Member");
    await edit.getByLabel(/New Password/).fill("Reset-Passw0rd-1!");
    await edit.getByRole("button", { name: "Save Changes" }).click();
    await expect(edit).toBeHidden();
    await expect(row).toContainText("Renamed Member");

    // Viewer → operator.
    await row.getByLabel("Role for Renamed Member").selectOption("operator");
    await expect(page.getByText("Role updated")).toBeVisible();
    await expect.poll(async () => (await userById(page, user.id))?.role).toBe("operator");

    // Grant the second organization.
    await row.getByTitle("Edit allowed organizations").click();
    const orgs = page.getByRole("dialog", { name: "Edit Allowed Organizations" });
    await orgs.getByLabel("Add organization").selectOption(orgNs);
    await expect(orgs.getByRole("button", { name: `Remove ${orgNs}` })).toBeVisible();
    await orgs.getByRole("button", { name: "Save Access" }).click();
    await expect(orgs).toBeHidden();
    await expect
      .poll(async () => (await userById(page, user.id))?.allowedNamespaces.sort())
      .toEqual([NS, orgNs].sort());
    await expect(row).toContainText(orgNs);

    // The old password no longer works; the reset one does, and the member is an operator now.
    const stale = await signIn(browser, user.email, "Initial-Passw0rd!");
    await expectRejected(stale.page);
    await stale.ctx.close();
    const member = await signIn(browser, user.email, "Reset-Passw0rd-1!");
    await expectSignedIn(member.page);
    const nav = member.page.getByRole("navigation");
    await expect(nav.getByRole("button", { name: "Voice Playground", exact: true })).toBeVisible();
    await expect(nav.getByRole("button", { name: "Users & RBAC", exact: true })).toHaveCount(0);
    const switcher = member.page.getByLabel("Select Organization");
    await expect(switcher.locator(`option[value="${orgNs}"]`)).toHaveCount(1);
    await expect(switcher.locator('option[value="*"]')).toHaveCount(0);

    // Disabling ends the member's live session and blocks sign-in; enabling restores it.
    await row.getByRole("button", { name: "Disable", exact: true }).click();
    const disable = page.getByRole("dialog", { name: "Disable user 'Renamed Member'?" });
    await disable.getByRole("button", { name: "Disable User" }).click();
    await expect(disable).toBeHidden();
    await expect(row).toContainText("Disabled");
    await member.page.reload();
    await expectRejected(member.page);
    await loginThroughForm(member.page, user.email, "Reset-Passw0rd-1!");
    await expect(member.page.getByText("User account is disabled")).toBeVisible();
    await expectRejected(member.page);

    await row.getByRole("button", { name: "Enable", exact: true }).click();
    const enable = page.getByRole("dialog", { name: "Enable user 'Renamed Member'?" });
    await enable.getByRole("button", { name: "Enable User" }).click();
    await expect(enable).toBeHidden();
    await expect(row).toContainText("Active");
    // Re-enabling does not revive the session that was open when the account was disabled.
    await member.page.goto("/");
    await expectRejected(member.page);
    await loginThroughForm(member.page, user.email, "Reset-Passw0rd-1!");
    await expectSignedIn(member.page);
    await member.ctx.close();
  } finally {
    await apiFromPage(page, "DELETE", `/v1/admin/users/${user.id}`);
    if (org.json?.id) await apiFromPage(page, "DELETE", `/v1/projects/${org.json.id}`);
  }
  expect(errors).toEqual([]);
});

test("a member changes their own password from the sidebar", async ({ page, browser }) => {
  await page.goto("/");
  const user = await createUser(page, "operator", "Before-Passw0rd!");
  try {
    const member = await signIn(browser, user.email, "Before-Passw0rd!");
    const errors = failOnPageErrors(member.page);
    await expectSignedIn(member.page);

    await member.page.getByRole("button", { name: "Password", exact: true }).click();
    const dialog = member.page.getByRole("dialog", { name: /Change Password/i });
    // A wrong current password is refused with a message, and the dialog stays open.
    await dialog.getByLabel("Current password").fill("Not-My-Passw0rd!");
    await dialog.getByLabel("New password (min 12 chars)").fill("After-Passw0rd-2!");
    await dialog.getByRole("button", { name: "Update Password" }).click();
    await expect(dialog.locator(".bg-rose-50")).toBeVisible();
    await expect(dialog).toBeVisible();

    await dialog.getByLabel("Current password").fill("Before-Passw0rd!");
    await dialog.getByRole("button", { name: "Update Password" }).click();
    await expect(member.page.getByText("Password updated")).toBeVisible();
    await expect(dialog).toBeHidden();

    await member.page.getByRole("button", { name: "Sign out" }).click();
    await expectRejected(member.page);
    await loginThroughForm(member.page, user.email, "Before-Passw0rd!");
    await expectRejected(member.page);
    await loginThroughForm(member.page, user.email, "After-Passw0rd-2!");
    await expectSignedIn(member.page);
    expect(errors).toEqual([]);
    await member.ctx.close();
  } finally {
    await apiFromPage(page, "DELETE", `/v1/admin/users/${user.id}`);
  }
});

test("a viewer gets a read-only dashboard", async ({ page, browser }) => {
  await page.goto("/");
  const user = await createUser(page, "viewer", "Viewer-Passw0rd!");
  try {
    const { ctx, page: viewer } = await signIn(browser, user.email, "Viewer-Passw0rd!");
    const errors = failOnPageErrors(viewer);
    await expectSignedIn(viewer);
    await expect(viewer.getByText("Read-only mode")).toBeVisible();

    const nav = viewer.getByRole("navigation");
    for (const hidden of ["Voice Playground", "AI Providers & Secrets", "SIP & Telephony", "Users & RBAC", "Audit Logs"]) {
      await expect(nav.getByRole("button", { name: hidden, exact: true })).toHaveCount(0);
    }

    await openSection(viewer, "Agents & Pools");
    await expect(viewer.getByRole("row").filter({ hasText: "example-livekit-agent" })).toBeVisible();
    await expect(viewer.getByRole("button", { name: "Deploy Agent" })).toHaveCount(0);
    await expect(viewer.getByRole("button", { name: /^Rolling restart / })).toHaveCount(0);
    await expect(viewer.getByRole("button", { name: /^Increase warm target/ })).toHaveCount(0);

    await openSection(viewer, "Webhooks", "Signed Event Webhooks");
    await expect(viewer.getByRole("button", { name: "Add Webhook" })).toHaveCount(0);

    // The API enforces the same thing the UI hides.
    const write = await apiFromPage(viewer, "POST", "/v1/agents", {
      name: uniqueName("ui-denied"),
      namespace: NS,
      spec: { image: RUNNER_IMAGE }
    });
    expect(write.status).toBe(403);
    expect(errors).toEqual([]);
    await ctx.close();
  } finally {
    await apiFromPage(page, "DELETE", `/v1/admin/users/${user.id}`);
  }
});

test("an org admin manages members of their organization but cannot grant system admin", async ({
  page,
  browser
}) => {
  await page.goto("/");
  const orgAdmin = await createUser(page, "admin", "OrgAdmin-Passw0rd!");
  const managed = await createUser(page, "viewer", "Managed-Passw0rd!");
  try {
    const { ctx, page: admin } = await signIn(browser, orgAdmin.email, "OrgAdmin-Passw0rd!");
    const errors = failOnPageErrors(admin);
    await expectSignedIn(admin);
    const nav = admin.getByRole("navigation");
    await expect(nav.getByRole("button", { name: "Audit Logs", exact: true })).toBeVisible();
    await openSection(admin, "Audit Logs");
    await expect(admin.getByText(`scoped to ${NS}`)).toBeVisible();
    await openSection(admin, "Users & RBAC");

    const row = admin.getByRole("row").filter({ hasText: managed.email });
    const role = row.getByLabel(`Role for ${managed.name}`);
    await expect(role).toBeEnabled();
    await expect(role.locator('option[value="system_admin"]')).toHaveCount(0);
    await role.selectOption("operator");
    await expect(admin.getByText("Role updated")).toBeVisible();
    await expect.poll(async () => (await userById(page, managed.id))?.role).toBe("operator");

    // Their own row is locked, and the API refuses self-promotion.
    const self = admin.getByRole("row").filter({ hasText: orgAdmin.email });
    await expect(self.getByLabel(`Role for ${orgAdmin.name}`)).toBeDisabled();
    const promote = await apiFromPage(admin, "PATCH", `/v1/admin/users/${orgAdmin.id}`, {
      role: "system_admin"
    });
    expect(promote.status).toBeGreaterThanOrEqual(400);
    expect((await userById(page, orgAdmin.id))?.role).toBe("admin");
    expect(errors).toEqual([]);
    await ctx.close();
  } finally {
    await apiFromPage(page, "DELETE", `/v1/admin/users/${managed.id}`);
    await apiFromPage(page, "DELETE", `/v1/admin/users/${orgAdmin.id}`);
  }
});
