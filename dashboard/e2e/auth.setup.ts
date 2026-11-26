import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { expect, test as setup } from "@playwright/test";
import { ADMIN_STATE } from "../playwright.config";
import { ADMIN_EMAIL, adminPassword, loginThroughForm } from "./support";

setup("sign in as the bootstrap admin through the login form", async ({ page }) => {
  await loginThroughForm(page, ADMIN_EMAIL, adminPassword());
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();
  await expect(page.getByText(ADMIN_EMAIL)).toBeVisible();
  mkdirSync(dirname(ADMIN_STATE), { recursive: true });
  await page.context().storageState({ path: ADMIN_STATE });
});
