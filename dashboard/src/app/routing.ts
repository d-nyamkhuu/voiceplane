const VALID_TABS = new Set([
  "overview",
  "sessions",
  "audit",
  "agents",
  "playground",
  "secrets",
  "webhooks",
  "sip",
  "organizations",
  "apikeys",
  "users"
]);

export function readRouteFromUrl(): { tab: string; org: string | null } {
  const seg = window.location.pathname.replace(/^\/+|\/+$/g, "").split("/")[0] || "overview";
  const tab = VALID_TABS.has(seg) ? seg : "overview";
  const params = new URLSearchParams(window.location.search);
  const org = params.get("org");
  return { tab, org };
}

export function writeRouteToUrl(tab: string, org: string, replace = false) {
  const params = new URLSearchParams(window.location.search);
  if (org) params.set("org", org);
  const qs = params.toString();
  const nextUrl = `/${tab}${qs ? `?${qs}` : ""}`;
  if (window.location.pathname + window.location.search !== nextUrl) {
    if (replace) window.history.replaceState({ tab, org }, "", nextUrl);
    else window.history.pushState({ tab, org }, "", nextUrl);
  }
}
