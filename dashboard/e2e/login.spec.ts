import { expect, test } from "@playwright/test";
import { ADMIN_EMAIL, adminPassword, loginThroughForm } from "./support";

// These tests manage their own session instead of reusing the admin storage state.
test.use({ storageState: { cookies: [], origins: [] } });

test("a wrong password is rejected and does not sign in", async ({ page }) => {
  await loginThroughForm(page, ADMIN_EMAIL, `${adminPassword()}-wrong`);
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
  await expect(page.getByText(/invalid|incorrect|401/i).first()).toBeVisible();
  const me = await page.request.get("/auth/me");
  expect((await me.json()).authenticated).toBeFalsy();
});

test("signing out ends the session and protected pages need a new sign-in", async ({ page }) => {
  await loginThroughForm(page, ADMIN_EMAIL, adminPassword());
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();

  // A deep link after sign-out lands on the login form, not on the page.
  await page.goto("/users");
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
  await expect(page.getByRole("heading", { level: 1, name: "Users & RBAC" })).toHaveCount(0);
});
