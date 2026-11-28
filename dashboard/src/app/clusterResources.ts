/** The app-wide resources `useClusterData` can load. */
export type ClusterResource = "overview" | "agents" | "pods" | "sessions" | "secrets";

/**
 * `live`: re-fetched on every poll tick while the view needs it.
 * `once`: fetched when missing for the current organization (and on manual
 * or page-triggered refreshes), but not polled.
 */
export interface ResourcePlan {
  live: ClusterResource[];
  once: ClusterResource[];
}

/** Overview shows the five newest sessions; the Sessions page loads its own list. */
export const OVERVIEW_SESSIONS_LIMIT = 5;

/**
 * Which cluster resources the current view reads. Pages not listed here
 * (Sessions, Webhooks, API keys, Users, Audit) fetch their own data, so the
 * app-wide poll sends nothing for them.
 */
export function clusterResourcesFor(
  tab: string,
  opts: { canOperate: boolean; paletteOpen?: boolean; logDrawerOpen?: boolean }
): ResourcePlan {
  const live = new Set<ClusterResource>();
  const once = new Set<ClusterResource>();
  const secretsIfAllowed = (set: Set<ClusterResource>) => {
    if (opts.canOperate) set.add("secrets");
  };

  switch (tab) {
    case "overview":
      live.add("overview").add("agents").add("pods").add("sessions");
      secretsIfAllowed(live);
      break;
    case "agents":
      live.add("agents").add("pods");
      secretsIfAllowed(live);
      // Only `defaultRunnerImage` is read here; it doesn't change while the page is open.
      once.add("overview");
      break;
    case "secrets":
      live.add("agents");
      secretsIfAllowed(live);
      break;
    case "sip":
      // Pickers; kept live so an agent/secret created elsewhere shows up without a reload.
      live.add("agents");
      secretsIfAllowed(live);
      break;
    case "organizations":
      live.add("agents").add("pods");
      break;
    case "playground":
      live.add("agents");
      break;
    default:
      break;
  }

  // The command palette searches agents and pods; the log drawer shows pod waiting state.
  if (opts.paletteOpen) live.add("agents").add("pods");
  if (opts.logDrawerOpen) live.add("pods");

  for (const r of live) once.delete(r);
  return { live: [...live].sort(), once: [...once].sort() };
}

export function planKey(plan: ResourcePlan): string {
  return `${plan.live.join(",")}|${plan.once.join(",")}`;
}
