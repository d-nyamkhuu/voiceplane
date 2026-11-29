import { expect, test } from "@playwright/test";
import { ensureAgent, openSection } from "./support";

const NS = "voiceplane-agents";

// The telephony WebSocket rejects the static secret in its query string (S6/S7), so the page
// must never hand out a direct /ws/{carrier} URL with ?token= in it; only the inbound webhook
// URL (which mints a single-use stream token) carries the secret.
test("carrier URLs: webhook carries the secret, direct WebSocket URLs never do", async ({
  page
}) => {
  await page.goto("/");
  const agent = await ensureAgent(page, NS);
  try {
    await openSection(page, "SIP & Telephony");
    await expect(page.getByText("Direct WebSocket URL (Authorization header)")).toBeVisible();

    const copyButtons = page.getByRole("button", { name: /^Copy \// });
    await expect(copyButtons.first()).toBeVisible();
    const labels = await copyButtons.evaluateAll((els) =>
      els.map((el) => el.getAttribute("aria-label") ?? "")
    );
    const ws = labels.filter((l) => l.startsWith("Copy /ws/"));
    const webhooks = labels.filter((l) => l.startsWith("Copy /v1/public/webhooks/"));
    expect(ws.length).toBeGreaterThanOrEqual(7);
    expect(webhooks.length).toBe(ws.length);
    for (const l of ws) expect(l).not.toContain("token=");
    for (const l of webhooks) expect(l).toContain("?token=<VOICEPLANE_TELEPHONY_AUTH_SECRET>");
  } finally {
    await agent.cleanup();
  }
});
