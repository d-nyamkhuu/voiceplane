import { test as teardown } from "@playwright/test";
import { ADMIN_STATE } from "../playwright.config";
import { apiFromPage } from "./support";

// Runs once after the whole suite (the setup project's teardown). Every spec names what it
// creates `ui-<kind>-<unique>`, and cleans up after itself; this sweep catches what a timed-out or
// interrupted test could not (its page is gone by the time its `finally` runs), so reruns
// against the same cluster start clean.
const NS = process.env.VOICEPLANE_E2E_NAMESPACE ?? "voiceplane-agents";
// Only the exact names the specs mint: a known prefix plus uniqueName()'s base-36 suffix. The
// sweep must never touch anything else on the target, which need not be a throwaway cluster.
const PREFIXES = "e2e|hook|acl|tone|quick|rec|key|org|ops|secret|pull|sip-in|sip-out|sip-rule";
const OURS = new RegExp(`^ui-(${PREFIXES})-[a-z0-9]{8,12}$`);
const OUR_USERS = /^ui-(e2e|viewer|operator|admin)-[a-z0-9]{8,12}@acme\.example$/;

teardown.use({ storageState: ADMIN_STATE });

teardown("remove leftover ui-* test resources", async ({ page }) => {
  await page.goto("/");
  const list = async <T>(path: string) => (await apiFromPage<T[]>(page, "GET", path)).json ?? [];
  const removed: string[] = [];
  const del = async (label: string, path: string) => {
    const r = await apiFromPage(page, "DELETE", path);
    if (r.status < 300) removed.push(label);
  };

  for (const a of await list<{ name: string }>(`/v1/agents?namespace=${NS}`)) {
    if (OURS.test(a.name)) await del(`agent ${a.name}`, `/v1/agents/${a.name}?namespace=${NS}`);
  }
  for (const w of await list<{ id: string; name: string }>(`/v1/webhooks?namespace=${NS}`)) {
    if (OURS.test(w.name)) await del(`webhook ${w.name}`, `/v1/webhooks/${w.id}`);
  }
  for (const s of await list<{ name: string }>(`/v1/secrets?namespace=${NS}`)) {
    if (OURS.test(s.name)) await del(`secret ${s.name}`, `/v1/secrets/${s.name}?namespace=${NS}`);
  }
  // LiveKit SIP objects come back in LiveKit's own shape (snake_case or camelCase ids).
  type SipObj = { name?: string; sip_trunk_id?: string; sipTrunkId?: string; sip_dispatch_rule_id?: string; sipDispatchRuleId?: string };
  for (const [kind, idOf] of [
    ["trunks", (o: SipObj) => o.sip_trunk_id ?? o.sipTrunkId],
    ["outbound-trunks", (o: SipObj) => o.sip_trunk_id ?? o.sipTrunkId],
    ["dispatch-rules", (o: SipObj) => o.sip_dispatch_rule_id ?? o.sipDispatchRuleId]
  ] as const) {
    for (const o of await list<SipObj>(`/v1/sip/${kind}?namespace=${NS}`)) {
      const id = idOf(o);
      if (id && o.name && OURS.test(o.name)) {
        await del(`sip ${kind} ${o.name}`, `/v1/sip/${kind}/${id}?namespace=${NS}`);
      }
    }
  }
  for (const u of await list<{ id: string; email: string }>("/v1/admin/users")) {
    if (OUR_USERS.test(u.email)) {
      await del(`user ${u.email}`, `/v1/admin/users/${u.id}`);
    }
  }
  for (const p of await list<{ id: string; name: string }>("/v1/projects")) {
    if (OURS.test(p.name)) await del(`organization ${p.name}`, `/v1/projects/${p.id}`);
  }
  if (removed.length) console.log(`e2e cleanup removed leftovers: ${removed.join(", ")}`);
});
