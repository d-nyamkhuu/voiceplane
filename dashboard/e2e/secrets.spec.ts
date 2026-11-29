import { expect, test, type Page } from "@playwright/test";
import { apiFromPage, failOnPageErrors, openSection, RUNNER_IMAGE, uniqueName } from "./support";

const NS = "voiceplane-agents";

interface SecretSummary {
  name: string;
  keys: string[];
  type?: string;
}

async function listSecrets(page: Page): Promise<SecretSummary[]> {
  return (await apiFromPage<SecretSummary[]>(page, "GET", `/v1/secrets?namespace=${NS}`)).json ?? [];
}

test("raw secret set: create, rotate one key and add another, then delete", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-secret");
  await page.goto("/");
  await openSection(page, "AI Providers & Secrets");

  try {
    await page.getByRole("button", { name: "New Secret Set" }).click();
    const create = page.getByRole("dialog", { name: "Create Secret Set" });
    await create.getByLabel("Secret Set Name").fill(name);
    const values = create.getByLabel("Key value");
    await values.nth(0).fill("sk-openai-test");
    await values.nth(1).fill("dg-test");
    // Values are masked until revealed.
    await expect(values.nth(0)).toHaveAttribute("type", "password");
    await create.getByRole("button", { name: "Show value" }).first().click();
    await expect(values.nth(0)).toHaveAttribute("type", "text");
    await create.getByRole("button", { name: "Save Secret Set" }).click();
    await expect(create).toBeHidden();

    await page.getByRole("button", { name: /^Raw Secret Sets/ }).click();
    // Each secret set is a card: its name, type and key-name chips (never values).
    const card = page.locator("div").filter({ has: page.getByText(name, { exact: true }) }).filter({
      has: page.getByRole("button", { name: `Edit secret ${name}` })
    }).last();
    await expect(card).toContainText("OPENAI_API_KEY");
    await expect(card).toContainText("DEEPGRAM_API_KEY");
    // Secret values never reach the page.
    await expect(page.getByText("sk-openai-test")).toHaveCount(0);

    await page.getByRole("button", { name: `Edit secret ${name}` }).click();
    const rotate = page.getByRole("dialog", { name: `Rotate / Add Keys · ${name}` });
    await rotate.getByRole("button", { name: "Add Secret Key" }).click();
    await rotate.getByLabel("Key name").last().fill("CARTESIA_API_KEY");
    await rotate.getByLabel("Key value").last().fill("cartesia-test");
    await rotate.getByRole("button", { name: "Save Secret Set" }).click();
    await expect(rotate).toBeHidden();
    await expect
      .poll(async () => (await listSecrets(page)).find((s) => s.name === name)?.keys.sort())
      .toEqual(["CARTESIA_API_KEY", "DEEPGRAM_API_KEY", "OPENAI_API_KEY"]);

    await page.getByRole("button", { name: `Delete secret ${name}` }).click();
    const confirm = page.getByRole("dialog", { name: `Delete secret '${name}'?` });
    await confirm.getByRole("button", { name: "Delete Secret" }).click();
    await expect(page.getByRole("button", { name: `Edit secret ${name}` })).toHaveCount(0);
  } finally {
    if ((await listSecrets(page)).some((s) => s.name === name)) {
      await apiFromPage(page, "DELETE", `/v1/secrets/${name}?namespace=${NS}`);
    }
  }
  expect(errors).toEqual([]);
});

test("image pull secret: create a registry credential, then delete it", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const name = uniqueName("ui-pull");
  await page.goto("/secrets");

  try {
    await page.getByRole("button", { name: /^Image Pull Secrets/ }).click();
    await page.getByRole("button", { name: "Add Image Pull Secret" }).first().click();
    const dialog = page.getByRole("dialog", { name: "Add Image Pull Secret" });
    await dialog.getByLabel("Secret Name").fill(name);
    await dialog.getByLabel("Registry Server").fill("ghcr.io");
    await dialog.getByLabel("Username").fill("ci-bot");
    await dialog.getByLabel("Password / Access Token").fill("ghp_test_token");
    await dialog.getByRole("button", { name: "Save Registry Secret" }).click();
    await expect(dialog).toBeHidden();

    await expect(page.getByRole("button", { name: `Delete pull secret ${name}` })).toBeVisible();
    await expect(page.getByText("ghp_test_token")).toHaveCount(0);

    await page.getByRole("button", { name: `Delete pull secret ${name}` }).click();
    const confirm = page.getByRole("dialog", { name: `Delete secret '${name}'?` });
    await confirm.getByRole("button", { name: "Delete Secret" }).click();
    await expect(page.getByRole("button", { name: `Delete pull secret ${name}` })).toHaveCount(0);
  } finally {
    if ((await listSecrets(page)).some((s) => s.name === name)) {
      await apiFromPage(page, "DELETE", `/v1/secrets/${name}?namespace=${NS}`);
    }
  }
  expect(errors).toEqual([]);
});

test("AI provider preset: configure OpenAI secret set and bind it to an agent", async ({ page }) => {
  const errors = failOnPageErrors(page);
  const secretName = uniqueName("ui-prov");
  const agentName = uniqueName("ui-prov-bot");
  await page.goto("/secrets");

  const deployed = await apiFromPage(page, "POST", "/v1/agents", {
    name: agentName,
    namespace: NS,
    botCode: "async def bot(runner_args):\n    pass\n",
    spec: {
      image: RUNNER_IMAGE,
      scaling: { minAgents: 0, maxAgents: 1 },
      transports: { default: "livekit" }
    }
  });
  expect(deployed.status).toBe(200);

  try {
    await page.reload();
    await expect(page.getByRole("heading", { level: 1, name: "AI Providers & Secrets" })).toBeVisible();

    const search = page.getByPlaceholder(/Search \d+ AI providers/);
    await search.fill("OpenAI");
    const openAiCard = page
      .locator("div.rounded-xl")
      .filter({ hasText: "OPENAI_API_KEY" })
      .filter({ has: page.getByRole("button", { name: /^(Set Up|Configure)$/ }) })
      .first();
    await expect(openAiCard).toBeVisible();
    await openAiCard.getByRole("button", { name: /^(Set Up|Configure)$/ }).click();

    const drawer = page.getByRole("dialog", { name: /Configure OpenAI/ });
    await expect(drawer).toBeVisible();

    const targetSelect = drawer.getByLabel("Target Secret Set");
    if (await targetSelect.isVisible().catch(() => false)) {
      await targetSelect.selectOption("__new__");
    }
    await drawer.getByPlaceholder("ai-provider-secrets").fill(secretName);
    await drawer.locator('input[type="password"]').first().fill("sk-test-openai-preset-123");
    await drawer.getByLabel("Bind to Agent").selectOption(agentName);
    await drawer.getByRole("button", { name: "Save Secret" }).click();
    await expect(drawer).toBeHidden({ timeout: 20_000 });

    const created = (await listSecrets(page)).find((s) => s.name === secretName);
    expect(created?.keys).toContain("OPENAI_API_KEY");

    const agentRes = await apiFromPage<{ spec: { secretRefs?: string[] } }>(
      page,
      "GET",
      `/v1/agents/${encodeURIComponent(agentName)}?namespace=${NS}`
    );
    expect(agentRes.json?.spec.secretRefs ?? []).toContain(secretName);
  } finally {
    await apiFromPage(page, "DELETE", `/v1/agents/${encodeURIComponent(agentName)}?namespace=${NS}`);
    if ((await listSecrets(page)).some((s) => s.name === secretName)) {
      await apiFromPage(page, "DELETE", `/v1/secrets/${secretName}?namespace=${NS}`);
    }
  }
  expect(errors).toEqual([]);
});
