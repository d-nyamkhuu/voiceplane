import { expect, test } from "@playwright/test";
import { apiFromPage, failOnPageErrors, openSection, uniqueName } from "./support";

const NS = "voiceplane-agents";

interface AgentJson {
  name: string;
  spec: { scaling: { minAgents: number }; transports: { transferAllowlist?: string[] } };
}

test("deploy an agent with a call-transfer allowlist, edit it, then delete it", async ({
  page
}) => {
  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-e2e");
  await page.goto("/");
  await openSection(page, "Agents & Pools");

  try {
    await page.getByRole("button", { name: "Deploy Agent" }).first().click();
    const drawer = page.getByRole("dialog", { name: "Deploy New Agent" });
    await expect(drawer).toBeVisible();

    await drawer.getByLabel("Agent Name").fill(name);

    // No warm pods: the test checks the control plane, not pod scheduling.
    await drawer.getByRole("button", { name: "Scaling & Compute" }).click();
    const decrease = drawer.getByRole("button", { name: "Decrease min agents" });
    await decrease.click();
    await decrease.click();

    await drawer.getByRole("button", { name: "Transports" }).click();
    const allowlist = drawer.getByLabel(/Call transfer allowlist/);

    // Invalid entries are flagged while typing and block the deploy.
    await allowlist.fill("*\nhttp://evil.example");
    await expect(drawer.getByText(/a prefix entry needs a fixed prefix/)).toBeVisible();
    await expect(drawer.getByText(/not an E\.164 number, extension, or sip/)).toBeVisible();
    await drawer.getByRole("button", { name: "Deploy Agent" }).click();
    await expect(drawer.getByText(/^Transfer allowlist:/)).toBeVisible();
    expect((await apiFromPage(page, "GET", `/v1/agents/${name}?namespace=${NS}`)).status).toBe(
      404
    );

    await allowlist.fill("+1800555*\nsip:support@pbx.example.com\n+1800555*");
    await expect(drawer.getByText("(2 entries)")).toBeVisible();
    await drawer.getByRole("button", { name: "Deploy Agent" }).click();
    await expect(drawer).toBeHidden({ timeout: 30_000 });
    await expect(page.getByText(`Deployed '${name}'`)).toBeVisible();

    const created = await apiFromPage<AgentJson>(page, "GET", `/v1/agents/${name}?namespace=${NS}`);
    expect(created.status).toBe(200);
    expect(created.json?.spec.scaling.minAgents).toBe(0);
    expect(created.json?.spec.transports.transferAllowlist).toEqual([
      "+1800555*",
      "sip:support@pbx.example.com"
    ]);

    // Re-opening the agent shows the stored allowlist; edit it and roll out.
    await page.getByRole("button", { name: `Edit ${name}` }).click();
    const edit = page.getByRole("dialog", { name: `Edit Agent · ${name}` });
    await edit.getByRole("button", { name: "Transports" }).click();
    const editList = edit.getByLabel(/Call transfer allowlist/);
    await expect(editList).toHaveValue("+1800555*\nsip:support@pbx.example.com");
    await editList.fill("2000");
    await edit.getByRole("button", { name: "Save & Roll Out" }).click();
    await expect(edit).toBeHidden({ timeout: 30_000 });
    await expect
      .poll(async () => {
        const r = await apiFromPage<AgentJson>(page, "GET", `/v1/agents/${name}?namespace=${NS}`);
        return r.json?.spec.transports.transferAllowlist;
      })
      .toEqual(["2000"]);

    // Delete through the confirm dialog.
    await page.getByRole("button", { name: `Delete ${name}` }).click();
    const confirm = page.getByRole("dialog", { name: `Delete agent '${name}'?` });
    await confirm.getByRole("button", { name: "Delete Agent" }).click();
    await expect(page.getByText(`Deleted agent '${name}'`)).toBeVisible();
    await expect(page.getByRole("button", { name: `Edit ${name}` })).toHaveCount(0);
    await expect
      .poll(async () => (await apiFromPage(page, "GET", `/v1/agents/${name}?namespace=${NS}`)).status)
      .toBe(404);
  } finally {
    await apiFromPage(page, "DELETE", `/v1/agents/${name}?namespace=${NS}`);
  }
  expect(errors).toEqual([]);
});

test("deploy and edit inline bot.py source code in the agent drawer", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-code");
  const v1 = "# ui-e2e-bot-v1\nasync def bot(runner_args):\n    await runner_args.cancel_event.wait()\n";
  const v2 = "# ui-e2e-bot-v2\nasync def bot(runner_args):\n    await runner_args.cancel_event.wait()\n";

  await page.goto("/agents");
  await expect(page.getByRole("heading", { level: 1, name: "Agents & Pools" })).toBeVisible();

  try {
    await page.getByRole("button", { name: "Deploy Agent" }).first().click();
    const drawer = page.getByRole("dialog", { name: "Deploy New Agent" });
    await expect(drawer).toBeVisible();

    await drawer.getByLabel("Agent Name").fill(name);
    await drawer.getByRole("button", { name: /Python Code \(bot\.py\)/ }).click();
    await drawer.locator("textarea").first().fill(v1);

    await drawer.getByRole("button", { name: "Scaling & Compute" }).click();
    const dec = drawer.getByRole("button", { name: "Decrease min agents" });
    await dec.click();
    await dec.click();

    await drawer.getByRole("button", { name: "Deploy Agent" }).click();
    await expect(drawer).toBeHidden({ timeout: 30_000 });
    await expect(page.getByText(`Deployed '${name}'`)).toBeVisible();

    const code1 = await apiFromPage<{ code: string }>(
      page,
      "GET",
      `/v1/agents/${name}/code?namespace=${NS}`
    );
    expect(code1.status).toBe(200);
    expect(code1.json?.code).toContain("# ui-e2e-bot-v1");

    const rev1 = (
      await apiFromPage<{ revision: string }>(page, "GET", `/v1/agents/${name}?namespace=${NS}`)
    ).json?.revision;

    await page.getByRole("button", { name: `Edit ${name}` }).click();
    const edit = page.getByRole("dialog", { name: `Edit Agent · ${name}` });
    await expect(edit).toBeVisible();
    const editor = edit.locator("textarea").first();
    await expect(editor).toHaveValue(/# ui-e2e-bot-v1/, { timeout: 20_000 });
    await editor.fill(v2);
    await edit.getByRole("button", { name: "Save & Roll Out" }).click();
    await expect(edit).toBeHidden({ timeout: 30_000 });

    await expect
      .poll(async () => {
        const r = await apiFromPage<{ code: string }>(
          page,
          "GET",
          `/v1/agents/${name}/code?namespace=${NS}`
        );
        return r.json?.code ?? "";
      })
      .toContain("# ui-e2e-bot-v2");

    const rev2 = (
      await apiFromPage<{ revision: string }>(page, "GET", `/v1/agents/${name}?namespace=${NS}`)
    ).json?.revision;
    expect(rev2).not.toBe(rev1);
  } finally {
    await apiFromPage(page, "DELETE", `/v1/agents/${name}?namespace=${NS}`);
  }
  expect(errors).toEqual([]);
});
