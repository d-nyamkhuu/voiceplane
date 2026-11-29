import { connect } from "node:net";
import { expect, test, type Page } from "@playwright/test";
import { failOnPageErrors } from "./support";

// Real SSO round trips against the kind test IdPs: Dex (OIDC) and Keycloak (SAML 2.0). The
// browser must reach them on the loopback ports the chart is configured with
// (deploy/kind/values-kind-enterprise.yaml); e2e/container-entry.sh port-forwards them.
const DEX = { host: "127.0.0.1", port: 15556 };
const KEYCLOAK = { host: "127.0.0.1", port: 18080 };

function reachable({ host, port }: { host: string; port: number }): Promise<boolean> {
  return new Promise((resolve) => {
    const sock = connect({ host, port, timeout: 1_500 });
    sock.once("connect", () => {
      sock.destroy();
      resolve(true);
    });
    sock.once("error", () => resolve(false));
    sock.once("timeout", () => {
      sock.destroy();
      resolve(false);
    });
  });
}

test.use({ storageState: { cookies: [], origins: [] } });

/** Locally an IdP that is not running skips its tests; in CI (where the release workflow
 * deploys both IdPs) an unreachable one is a failure, never a silent skip. */
async function requireIdp(idp: { host: string; port: number }, name: string) {
  const up = await reachable(idp);
  if (!up && process.env.CI) throw new Error(`${name} is not reachable on ${idp.host}:${idp.port}`);
  test.skip(!up, `${name} is not reachable on ${idp.host}:${idp.port}`);
}

const UI_HOST = new URL(process.env.VOICEPLANE_UI_URL ?? "http://localhost:8000").host;

async function expectSignedInAs(page: Page, email: string) {
  await expect(page).toHaveURL(new RegExp(`${UI_HOST.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}/?`));
  await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible({
    timeout: 20_000
  });
  await expect(page.getByText(email, { exact: true })).toBeVisible();
}

async function signOut(page: Page) {
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
}

test("sign in with Dex (OIDC) and sign out", async ({ page }) => {
  await requireIdp(DEX, "Dex");
  const errors = failOnPageErrors(page);
  await page.goto("/");
  await page.getByRole("link", { name: "Continue with Dex" }).click();
  await expect(page).toHaveURL(/127\.0\.0\.1:15556\/dex\//);
  await page.getByRole("textbox", { name: "email address" }).fill("alice@acme.example");
  await page.getByRole("textbox", { name: "Password" }).fill("password");
  await page.getByRole("button", { name: "Login" }).click();
  // Dex shows a consent screen unless skipApprovalScreen is set.
  const grant = page.getByRole("button", { name: "Grant Access" });
  if (await grant.isVisible({ timeout: 2_000 }).catch(() => false)) await grant.click();

  await expectSignedInAs(page, "alice@acme.example");
  await signOut(page);
  // Signing out of Voiceplane ends the dashboard session: a reload stays signed out.
  await page.reload();
  await expect(page.getByRole("button", { name: "Sign In" })).toBeVisible();
  expect(errors).toEqual([]);
});

test("a wrong Dex password stays on the IdP and never reaches the dashboard", async ({ page }) => {
  await requireIdp(DEX, "Dex");
  await page.goto("/");
  await page.getByRole("link", { name: "Continue with Dex" }).click();
  await page.getByRole("textbox", { name: "email address" }).fill("alice@acme.example");
  await page.getByRole("textbox", { name: "Password" }).fill("not-the-password");
  await page.getByRole("button", { name: "Login" }).click();
  await expect(page.getByText(/Invalid (Email Address and password|username and password)/i)).toBeVisible();
  await expect(page).toHaveURL(/127\.0\.0\.1:15556/);
});

test("sign in with Keycloak (SAML 2.0) and sign out", async ({ page }) => {
  await requireIdp(KEYCLOAK, "Keycloak");
  const errors = failOnPageErrors(page);
  await page.goto("/");
  await page.getByRole("link", { name: /Continue with Keycloak/ }).click();
  await expect(page).toHaveURL(/127\.0\.0\.1:18080\/realms\/voiceplane\//);
  await page.getByLabel("Username or email").fill("saml-alice");
  await page.getByLabel("Password", { exact: true }).fill("SamlPass123!");
  await page.getByRole("button", { name: "Sign In" }).click();

  await expectSignedInAs(page, "saml-alice@acme.example");
  await signOut(page);
  expect(errors).toEqual([]);
});
