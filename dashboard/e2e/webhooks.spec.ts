import { createHmac } from "node:crypto";
import { expect, test } from "@playwright/test";
import { apiFromPage, failOnPageErrors, openSection, uniqueName } from "./support";

// In-cluster HMAC webhook sink (deploy/kind/enterprise/test-deps.yaml); the runner script
// port-forwards it to VOICEPLANE_SINK_URL.
const SINK_IN_CLUSTER = "http://webhook-sink.voiceplane-test-deps.svc.cluster.local:8080/events";
const SINK_URL = process.env.VOICEPLANE_SINK_URL ?? "http://127.0.0.1:18081";

// What the sink records per request (GET /events returns a JSON list of these).
interface SinkEvent {
  headers?: Record<string, string>;
  raw?: string;
  body?: unknown;
}

test("create a webhook, send a signed test delivery to the sink, see it in the logs, delete it", async ({
  page,
  request
}) => {
  const sinkUp = await request.get(`${SINK_URL}/events`).catch(() => null);
  test.skip(!sinkUp?.ok(), `webhook sink not reachable at ${SINK_URL}`);
  await request.delete(`${SINK_URL}/events`);

  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-hook");
  let webhookId: string | undefined;
  await page.goto("/");
  await openSection(page, "Webhooks", "Signed Event Webhooks");

  try {
    await page.getByRole("button", { name: "Add Webhook" }).first().click();
    const drawer = page.getByRole("dialog", { name: "Create Event Webhook" });
    await drawer.getByLabel("Label").fill(name);
    await drawer.getByLabel("Endpoint URL").fill(SINK_IN_CLUSTER);
    // Toggle an extra event on and a default one off.
    await drawer.getByRole("button", { name: "agent.deployed" }).click();
    await drawer.getByRole("button", { name: "session.error" }).click();
    await drawer.getByRole("button", { name: "Create Webhook" }).click();

    const created = page.getByRole("dialog", { name: new RegExp(`Webhook '${name}'`) });
    await expect(created).toBeVisible();
    const signingSecret = ((await created.locator("code").first().textContent()) ?? "").trim();
    expect(signingSecret).toMatch(/^whsec_/);
    await created.getByRole("button", { name: "I've saved this secret" }).click();

    const hooks = await apiFromPage<Array<{ id: string; name: string; events: string[] }>>(
      page,
      "GET",
      "/v1/webhooks?namespace=voiceplane-agents"
    );
    const hook = hooks.json?.find((h) => h.name === name);
    webhookId = hook?.id;
    expect(hook?.events.sort()).toEqual(["agent.deployed", "session.completed", "session.started"]);

    const row = page.getByRole("row").filter({ hasText: name });
    await row.getByRole("button", { name: "Test", exact: true }).click();
    await expect(page.getByText("Test webhook delivered")).toBeVisible({ timeout: 30_000 });

    // The sink received a request signed with the secret the dialog showed once.
    let received: SinkEvent | undefined;
    await expect
      .poll(
        async () => {
          const r = await request.get(`${SINK_URL}/events`);
          const events = (await r.json()) as SinkEvent[];
          received = events.at(-1);
          return events.length;
        },
        { timeout: 30_000 }
      )
      .toBeGreaterThan(0);
    const headers = received?.headers ?? {};
    const timestamp = headers["x-voiceplane-webhook-timestamp"] ?? "";
    const expected = createHmac("sha256", signingSecret)
      .update(`${timestamp}.${received?.raw ?? ""}`)
      .digest("hex");
    expect(headers["x-voiceplane-webhook-signature"]).toBe(`sha256=${expected}`);

    // Delivery log in the UI.
    await row.getByRole("button", { name: "Logs", exact: true }).click();
    await expect(page.getByText(/200 OK/).first()).toBeVisible();

    await page.getByRole("button", { name: `Delete webhook ${name}` }).click();
    const confirm = page.getByRole("dialog", { name: `Delete webhook '${name}'?` });
    await confirm.getByRole("button", { name: "Delete Webhook" }).click();
    await expect(page.getByRole("row").filter({ hasText: name })).toHaveCount(0);
    webhookId = undefined;
  } finally {
    if (webhookId) await apiFromPage(page, "DELETE", `/v1/webhooks/${webhookId}`);
  }
  expect(errors).toEqual([]);
});
