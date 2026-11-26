import React, { useMemo, useState } from "react";
import { Building2, CornerDownLeft, Layers, Plus, RefreshCw, Search, Terminal } from "lucide-react";
import { podDisplayState, type AgentResponse, type PodSummary } from "../api/client";
import { Modal, type OrgOption } from "../components/ui";
import type { NavItem } from "./Sidebar";

export interface PaletteEntry {
  id: string;
  group: string;
  label: string;
  meta?: string;
  icon: React.ComponentType<{ className?: string }>;
  onSelect: () => void;
}

/** Spotlight Command Palette items (Actions + Agents + Pods + Pages + Orgs). */
export function buildPaletteEntries({
  canOperate,
  activeNs,
  navItems,
  agents,
  pods,
  orgOptions,
  navigateTab,
  onRefresh,
  onInspectPodLogs,
  onSwitchOrg
}: {
  canOperate: boolean;
  activeNs: string;
  navItems: NavItem[];
  agents: AgentResponse[];
  pods: PodSummary[];
  orgOptions: OrgOption[];
  navigateTab: (tab: string, opts?: { openDeploy?: boolean; agentName?: string }) => void;
  onRefresh: () => void;
  onInspectPodLogs: (name: string, namespace: string) => void;
  onSwitchOrg: (ns: string) => void;
}): PaletteEntry[] {
  const list: PaletteEntry[] = [];

  if (canOperate && activeNs !== "*") {
    list.push({
      id: "act-deploy",
      group: "Quick Actions",
      label: "Deploy New Agent",
      meta: activeNs,
      icon: Plus,
      onSelect: () => navigateTab("agents", { openDeploy: true })
    });
  }
  list.push({
    id: "act-refresh",
    group: "Quick Actions",
    label: "Refresh Cluster Data",
    meta: "Sync now",
    icon: RefreshCw,
    onSelect: onRefresh
  });

  for (const item of navItems) {
    list.push({
      id: `page-${item.id}`,
      group: "Pages",
      label: item.label,
      icon: item.icon,
      onSelect: () => navigateTab(item.id)
    });
  }

  for (const a of agents) {
    list.push({
      id: `agent-${a.namespace}/${a.name}`,
      group: "Agents",
      label: a.name,
      meta: `${a.counts.warm} warm · ${a.spec.transports.default}`,
      icon: Layers,
      onSelect: () =>
        canOperate ? navigateTab("playground", { agentName: a.name }) : navigateTab("agents")
    });
  }

  for (const p of pods.slice(0, 12)) {
    list.push({
      id: `pod-${p.namespace}/${p.name}`,
      group: "Pod Logs",
      label: p.name,
      meta: podDisplayState(p),
      icon: Terminal,
      onSelect: () => onInspectPodLogs(p.name, p.namespace)
    });
  }

  for (const o of orgOptions) {
    list.push({
      id: `org-${o.namespace}`,
      group: "Switch Organization",
      label: o.label,
      meta: o.namespace,
      icon: Building2,
      onSelect: () => onSwitchOrg(o.namespace)
    });
  }

  return list;
}

/**
 * Mount only while open: the query and highlighted row start fresh each time.
 */
export function CommandPalette({
  entries,
  onClose
}: {
  entries: PaletteEntry[];
  onClose: () => void;
}) {
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return entries;
    return entries.filter(
      (e) =>
        e.label.toLowerCase().includes(q) ||
        (e.meta && e.meta.toLowerCase().includes(q)) ||
        e.group.toLowerCase().includes(q)
    );
  }, [entries, query]);

  const grouped = useMemo(() => {
    const groups: Array<{ heading: string; items: Array<PaletteEntry & { flatIdx: number }> }> = [];
    const map = new Map<string, Array<PaletteEntry & { flatIdx: number }>>();
    filtered.forEach((entry, flatIdx) => {
      let arr = map.get(entry.group);
      if (!arr) {
        arr = [];
        map.set(entry.group, arr);
        groups.push({ heading: entry.group, items: arr });
      }
      arr.push({ ...entry, flatIdx });
    });
    return groups;
  }, [filtered]);

  const safeIndex = filtered.length > 0 ? Math.min(index, filtered.length - 1) : 0;

  function choose(entry: PaletteEntry) {
    onClose();
    entry.onSelect();
  }

  function handleKeyDown(e: React.KeyboardEvent) {
    if (filtered.length === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setIndex((i) => (Math.min(i, filtered.length - 1) + 1) % filtered.length);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setIndex((i) => (Math.min(i, filtered.length - 1) - 1 + filtered.length) % filtered.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const chosen = filtered[safeIndex];
      if (chosen) choose(chosen);
    }
  }

  return (
    <Modal open title="Command Palette" onClose={onClose} maxWidth="max-w-lg" hideHeader>
      <div className="flex flex-col">
        <div className="flex items-center gap-2.5 border-b border-slate-200 px-4 py-3">
          <Search className="h-4 w-4 shrink-0 text-slate-400" />
          <input
            autoFocus
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setIndex(0);
            }}
            onKeyDown={handleKeyDown}
            aria-label="Search pages, agents, actions and organizations"
            placeholder="Jump to a page, agent, pod log, action, or org..."
            className="w-full bg-transparent text-sm text-slate-900 placeholder:text-slate-400 focus:outline-none"
          />
          <kbd className="shrink-0 rounded border border-slate-200 bg-slate-50 px-1.5 py-0.5 font-mono text-[11px] text-slate-500">
            ESC
          </kbd>
        </div>

        <div className="max-h-[380px] overflow-y-auto p-2">
          {grouped.length === 0 ? (
            <div className="px-4 py-8 text-center text-xs text-slate-500">
              No matching pages, agents, pods, or organizations.
            </div>
          ) : (
            grouped.map((grp) => (
              <div key={grp.heading} className="mb-2 last:mb-0">
                <div className="px-2.5 py-1 text-[11px] font-semibold tracking-wider text-slate-400 uppercase">
                  {grp.heading}
                </div>
                <div className="space-y-0.5">
                  {grp.items.map((entry) => {
                    const Icon = entry.icon;
                    const isSelected = entry.flatIdx === safeIndex;
                    return (
                      <button
                        key={entry.id}
                        type="button"
                        onMouseEnter={() => setIndex(entry.flatIdx)}
                        onClick={() => choose(entry)}
                        className={`flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-2 text-left text-xs transition ${
                          isSelected
                            ? "bg-indigo-50 font-semibold text-indigo-700"
                            : "font-medium text-slate-700 hover:bg-slate-100"
                        }`}
                      >
                        <span className="flex min-w-0 items-center gap-2.5">
                          <Icon
                            className={`h-4 w-4 shrink-0 ${
                              isSelected ? "text-indigo-600" : "text-slate-400"
                            }`}
                          />
                          <span className="truncate">{entry.label}</span>
                        </span>
                        {entry.meta && (
                          <span className="shrink-0 font-mono text-[11px] text-slate-400">
                            {entry.meta}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              </div>
            ))
          )}
        </div>

        <div className="flex items-center justify-between border-t border-slate-200 bg-slate-50/80 px-4 py-2 text-[11px] text-slate-500">
          <span className="inline-flex items-center gap-3">
            <span>↑↓ Navigate</span>
            <span className="inline-flex items-center gap-1">
              <CornerDownLeft className="h-3 w-3" /> Select
            </span>
          </span>
          <span>
            {filtered.length} {filtered.length === 1 ? "result" : "results"}
          </span>
        </div>
      </div>
    </Modal>
  );
}
