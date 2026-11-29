import { expect, type Page } from "@playwright/test";

export const ADMIN_EMAIL = process.env.VOICEPLANE_ADMIN_EMAIL ?? "admin@voiceplane.local";

export const RUNNER_IMAGE = process.env.VOICEPLANE_RUNNER_IMAGE || "voiceplane/runner-base:dev";

export function adminPassword(): string {
  const pw = process.env.VOICEPLANE_ADMIN_PASSWORD;
  if (!pw) {
    throw new Error(
      "VOICEPLANE_ADMIN_PASSWORD is not set (make kind-e2e-ui reads it from the voiceplane-secrets Secret)"
    );
  }
  return pw;
}

/** A name unique to this run, so reruns against the same cluster never collide. */
export function uniqueName(prefix: string): string {
  return `${prefix}-${Date.now().toString(36)}${Math.floor(Math.random() * 1296)
    .toString(36)
    .padStart(2, "0")}`;
}

export async function loginThroughForm(page: Page, email: string, password: string) {
  await page.goto("/");
  await page.getByLabel("Email address").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Sign In" }).click();
}

/** Click a sidebar entry and wait for its page heading. */
export async function openSection(page: Page, label: string, heading: string = label) {
  await page.getByRole("navigation").getByRole("button", { name: label, exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: heading })).toBeVisible();
}

/**
 * Call the gateway from inside the page, so the request carries the dashboard's own session
 * cookie and Origin exactly like the SPA does. Used for verification and best-effort cleanup.
 */
export async function apiFromPage<T = unknown>(
  page: Page,
  method: string,
  path: string,
  body?: unknown
): Promise<{ status: number; json: T | null }> {
  return page.evaluate(
    async ({ method, path, body }) => {
      const res = await fetch(path, {
        method,
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body)
      });
      const text = await res.text();
      let json: unknown = null;
      try {
        json = text ? JSON.parse(text) : null;
      } catch {
        json = null;
      }
      return { status: res.status, json: json as never };
    },
    { method, path, body }
  );
}

/** Fail the test on uncaught page errors (React crashes surface here). */
export function failOnPageErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

/**
 * Ensure at least one agent exists in `namespace` so UI tests that inspect the Agents table,
 * SIP carrier URLs, or agent dropdowns work against fresh clusters without a pre-deployed
 * `example-livekit-agent`. Reuses an existing agent (preferring `example-livekit-agent`);
 * otherwise creates a zero-pod (`minAgents: 0`) `ui-e2e-*` agent using the Gateway's default
 * runner image and returns a `cleanup()` callback to remove it.
 */
export async function ensureAgent(
  page: Page,
  namespace: string = "voiceplane-agents"
): Promise<{ name: string; cleanup: () => Promise<void> }> {
  const existing = await apiFromPage<Array<{ name: string }>>(
    page,
    "GET",
    `/v1/agents?namespace=${encodeURIComponent(namespace)}`
  );
  const agents = existing.json ?? [];
  const preferred = agents.find((a) => a.name === "example-livekit-agent") ?? agents[0];
  if (preferred) {
    return { name: preferred.name, cleanup: async () => {} };
  }

  const name = uniqueName("ui-e2e");
  const created = await apiFromPage(page, "POST", "/v1/agents", {
    name,
    namespace,
    botCode: "async def bot(runner_args):\n    pass\n",
    spec: {
      scaling: { minAgents: 0, maxAgents: 1 },
      transports: { default: "livekit" }
    }
  });
  expect(created.status).toBe(200);
  return {
    name,
    cleanup: async () => {
      await apiFromPage(
        page,
        "DELETE",
        `/v1/agents/${encodeURIComponent(name)}?namespace=${encodeURIComponent(namespace)}`
      );
    }
  };
}
