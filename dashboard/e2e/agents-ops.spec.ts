import { expect, test, type Page } from "@playwright/test";
import { QUICK_EXIT_BOT } from "./bots";
import { apiFromPage, failOnPageErrors, uniqueName } from "./support";

const NS = "voiceplane-agents";

interface AgentJson {
  name: string;
  revision: string;
  canaryRevision?: string | null;
  spec: {
    scaling: { minAgents: number };
    env?: Array<{ name: string; value: string }>;
    canary?: { revision: string; weight: number } | null;
  };
}

async function agent(page: Page, name: string): Promise<AgentJson | null> {
  return (await apiFromPage<AgentJson>(page, "GET", `/v1/agents/${name}?namespace=${NS}`)).json;
}

async function deploy(page: Page, name: string, release: string) {
  const r = await apiFromPage(page, "POST", "/v1/agents", {
    name,
    namespace: NS,
    botCode: `${QUICK_EXIT_BOT}\n# release ${release}\n`,
    spec: {
      image: "voiceplane/runner-base:dev",
      scaling: { minAgents: 0, maxAgents: 2 },
      env: [{ name: "RELEASE", value: release }],
      transports: { default: "livekit" }
    }
  });
  expect(r.status, JSON.stringify(r.json)).toBe(200);
}

test.describe.configure({ mode: "serial" });

test("scale the warm pool, restart, roll back, and run a canary to abort and to promotion", async ({
  page
}) => {
  test.setTimeout(240_000);
  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-ops");
  await page.goto("/agents");

  try {
    // Two releases, so there is something to roll back to.
    await deploy(page, name, "v1");
    let rev1 = "";
    await expect
      .poll(async () => (rev1 = (await agent(page, name))?.revision ?? ""))
      .not.toBe("");
    await deploy(page, name, "v2");
    let rev2 = "";
    await expect
      .poll(async () => (rev2 = (await agent(page, name))?.revision ?? ""), { timeout: 30_000 })
      .not.toBe(rev1);

    await page.reload();
    const row = page.getByRole("row").filter({ hasText: name });
    await expect(row).toBeVisible();

    // Warm target: + then -, reflected in the spec.
    await page.getByRole("button", { name: `Increase warm target for ${name}` }).click();
    await expect.poll(async () => (await agent(page, name))?.spec.scaling.minAgents).toBe(1);
    await page.getByRole("button", { name: `Decrease warm target for ${name}` }).click();
    await expect.poll(async () => (await agent(page, name))?.spec.scaling.minAgents).toBe(0);

    await page.getByRole("button", { name: `Rolling restart ${name}` }).click();
    await expect(page.getByText(`Rolling restart triggered for '${name}'`)).toBeVisible();

    // Revision history and rollback to v1.
    await row.getByTitle("View revision history, rollback & canary rollout").click();
    const drawer = page.getByRole("dialog", { name: `Revisions & Canary · ${name}` });
    await expect(drawer.getByText(/Revision History \([2-9]\d*\)/)).toBeVisible();
    const v1Entry = drawer.locator("div").filter({ hasText: `rev-${rev1.slice(0, 7)}` }).filter({
      has: page.getByRole("button", { name: "Rollback" })
    }).last();
    await v1Entry.getByRole("button", { name: "Rollback" }).click();
    const rollback = page.getByRole("dialog", { name: new RegExp(`Roll back '${name}' to rev #`) });
    await rollback.getByRole("button", { name: "Confirm Rollback" }).click();
    await expect(rollback).toBeHidden();
    await expect
      .poll(async () => (await agent(page, name))?.spec.env?.find((e) => e.name === "RELEASE")?.value)
      .toBe("v1");
    await expect(drawer.getByText("Rollback", { exact: true }).first()).toBeVisible();
    // v1's hash now appears twice in the history; only the newest entry is the live one.
    await expect(drawer.getByText("Current Stable", { exact: true })).toHaveCount(1);

    // Canary from an existing revision (v2) at 25%, then abort.
    await drawer.getByRole("button", { name: "Select Existing Revision" }).click();
    const target = drawer.getByLabel("Target Canary Revision");
    const v2Value = await target
      .locator("option")
      .evaluateAll((opts, short) => {
        const o = (opts as HTMLOptionElement[]).find((x) => x.value.startsWith(short));
        return o?.value ?? "";
      }, rev2.slice(0, 7));
    expect(v2Value).not.toBe("");
    await target.selectOption(v2Value);
    await drawer.getByRole("button", { name: "25%", exact: true }).click();
    await drawer.getByRole("button", { name: "Apply Traffic Split" }).click();
    await expect.poll(async () => (await agent(page, name))?.spec.canary?.weight ?? 0).toBe(25);
    await expect(drawer.getByText(/Canary.*\(25%\)/).first()).toBeVisible();

    await drawer.getByRole("button", { name: "Abort Canary" }).click();
    const abort = page.getByRole("dialog", { name: `Abort canary rollout on '${name}'?` });
    await abort.getByRole("button", { name: "Abort Canary" }).click();
    await expect.poll(async () => (await agent(page, name))?.spec.canary?.weight ?? 0).toBe(0);
    await expect(drawer.getByText("100% Stable")).toBeVisible();

    // Canary again at 50%, then promote it to stable: v2 is back.
    await drawer.getByRole("button", { name: "Select Existing Revision" }).click();
    await drawer.getByLabel("Target Canary Revision").selectOption(v2Value);
    await drawer.getByRole("button", { name: "50%", exact: true }).click();
    await drawer.getByRole("button", { name: "Apply Traffic Split" }).click();
    await expect.poll(async () => (await agent(page, name))?.spec.canary?.weight ?? 0).toBe(50);
    await drawer.getByRole("button", { name: "Promote to 100%" }).click();
    const promote = page.getByRole("dialog", { name: /Promote canary rev-.* to 100% stable\?/ });
    await promote.getByRole("button", { name: "Promote to Stable" }).click();
    await expect(promote).toBeHidden();
    await expect
      .poll(async () => (await agent(page, name))?.spec.env?.find((e) => e.name === "RELEASE")?.value)
      .toBe("v2");
    await expect.poll(async () => (await agent(page, name))?.spec.canary?.weight ?? 0).toBe(0);
  } finally {
    await apiFromPage(page, "DELETE", `/v1/agents/${name}?namespace=${NS}`);
  }
  expect(errors).toEqual([]);
});
