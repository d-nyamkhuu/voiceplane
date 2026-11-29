import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  api,
  setActiveNamespace,
  type AgentResponse,
  type OrgQuotaRecord,
  type ProviderPreset,
  type SecretSetSummary,
  type SessionRecord,
  type SessionTimelineResponse,
  type WebhookDeliveryRecord,
  type WebhookRecord
} from "../api/client";
import { AgentRevisionsDrawer } from "../components/AgentRevisionsDrawer";
import { SessionTimelineDrawer } from "../components/SessionTimelineDrawer";
import { ToastProvider } from "../components/Toast";
import { buildNavGroups } from "../app/Sidebar";
import { Agents } from "./Agents";
import { AuditLogs } from "./AuditLogs";
import { Organizations } from "./Organizations";
import { Secrets } from "./Secrets";
import { Sessions } from "./Sessions";
import { Sip } from "./Sip";
import { Webhooks } from "./Webhooks";

function makeCodeAgent(name = "code-bot", namespace = "org-a"): AgentResponse {
  return {
    name,
    namespace,
    revision: "rev1111",
    phase: "Ready",
    generation: 3,
    spec: {
      image: "voiceplane/runner-base:dev",
      agentProfile: "agent-1x",
      codeConfigMap: `voiceplane-code-${name}`,
      scaling: {
        minAgents: 1,
        maxAgents: 5,
        cooldownSeconds: 300,
        reusePolicy: "Never",
        coldStartTimeoutSeconds: 60
      },
      session: {
        maxDurationSeconds: 3600,
        idleTimeoutSeconds: 300,
        drainGracePeriodSeconds: 3600
      },
      transports: { default: "livekit" },
      secretRefs: []
    },
    counts: { pending: 0, warm: 1, active: 0, draining: 0, total: 1 }
  };
}

beforeEach(() => {
  setActiveNamespace("org-a");
});

describe("H-17: Agents.tsx guards bot.py against loading placeholder overwrite", () => {
  it("clears botCode, disables Save on getAgentCode failure, and recovers on Retry", async () => {
    const agent = makeCodeAgent();
    vi.spyOn(api, "listSecrets").mockResolvedValue([]);
    const getCodeSpy = vi
      .spyOn(api, "getAgentCode")
      .mockRejectedValueOnce(new Error("503: ConfigMap temporarily unreachable"))
      .mockResolvedValueOnce({
        agentName: agent.name,
        namespace: agent.namespace,
        configMap: "voiceplane-code-code-bot",
        code: "async def bot(runner_args):\n    pass\n",
        sha256: "abc"
      });
    const upsertSpy = vi.spyOn(api, "upsertAgent").mockResolvedValue(agent);

    render(
      <ToastProvider>
        <Agents
          agents={[agent]}
          pods={[]}
          secrets={[]}
          organizations={[{ label: "org-a", namespace: "org-a" }]}
          canOperate={true}
          initialLoading={false}
          defaultRunnerImage="voiceplane/runner-base:dev"
          onSwitchOrg={vi.fn<(ns: string) => void>()}
          onNavigate={vi.fn<(tab: string) => void>()}
          onOpenPlayground={vi.fn<(name: string) => void>()}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
          onRefresh={vi.fn<() => void>()}
        />
      </ToastProvider>
    );

    fireEvent.click(screen.getByLabelText("Edit code-bot"));

    await waitFor(() =>
      expect(screen.getByText(/Unable to load existing bot\.py/i)).toBeInTheDocument()
    );
    const saveBtn = screen.getByRole("button", { name: /Reload bot\.py to Save/i });
    expect(saveBtn).toBeDisabled();

    // Textarea must be empty, never containing "# Loading bot.py..."
    const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
    expect(textarea.value).toBe("");
    expect(upsertSpy).not.toHaveBeenCalled();

    // Retry reloads real bot.py and re-enables Save.
    fireEvent.click(screen.getByRole("button", { name: /^Retry$/i }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Save & Roll Out/i })).toBeEnabled()
    );
    expect(getCodeSpy).toHaveBeenCalledTimes(2);
    expect((document.querySelector("textarea") as HTMLTextAreaElement).value).toContain(
      "async def bot"
    );
  });

  it("aborts an in-flight getAgentCode request when the drawer is closed", async () => {
    const agent = makeCodeAgent();
    vi.spyOn(api, "listSecrets").mockResolvedValue([]);
    let capturedSignal: AbortSignal | undefined;
    vi.spyOn(api, "getAgentCode").mockImplementation((_n, _ns, signal) => {
      capturedSignal = signal;
      return new Promise(() => {});
    });

    render(
      <ToastProvider>
        <Agents
          agents={[agent]}
          pods={[]}
          secrets={[]}
          organizations={[{ label: "org-a", namespace: "org-a" }]}
          canOperate={true}
          initialLoading={false}
          defaultRunnerImage="voiceplane/runner-base:dev"
          onSwitchOrg={vi.fn<(ns: string) => void>()}
          onNavigate={vi.fn<(tab: string) => void>()}
          onOpenPlayground={vi.fn<(name: string) => void>()}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
          onRefresh={vi.fn<() => void>()}
        />
      </ToastProvider>
    );

    fireEvent.click(screen.getByLabelText("Edit code-bot"));
    await waitFor(() => expect(capturedSignal).toBeDefined());
    expect(capturedSignal?.aborted).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: /^Cancel$/i }));
    expect(capturedSignal?.aborted).toBe(true);
  });
});

describe("H-18: Secrets.tsx does not clobber agentEnv/secretDigests after configureProvider", () => {
  it("does not send a redundant upsertAgent when configureProvider already attached the agent", async () => {
    const agent = makeCodeAgent("voice-bot", "org-a");
    const existingSecret: SecretSetSummary = {
      name: "shared-keys",
      namespace: "org-a",
      type: "Opaque",
      keys: ["OPENAI_API_KEY"]
    };
    const provider: ProviderPreset = {
      id: "openai",
      name: "OpenAI",
      category: "llm",
      description: "OpenAI LLM",
      docsUrl: "https://platform.openai.com/docs",
      secretFields: [
        {
          envVar: "OPENAI_API_KEY",
          label: "API Key",
          placeholder: "sk-...",
          required: true,
          configured: true
        }
      ],
      configFields: [
        {
          envVar: "OPENAI_MODEL",
          label: "Model",
          default: "gpt-4o",
          options: ["gpt-4o"]
        }
      ],
      configured: true
    };

    vi.spyOn(api, "listProviders").mockResolvedValue([provider]);
    const configureSpy = vi.spyOn(api, "configureProvider").mockResolvedValue({
      secretSet: existingSecret,
      attachedAgent: "voice-bot",
      newRevision: "rev2222"
    });
    const upsertSpy = vi.spyOn(api, "upsertAgent").mockResolvedValue(agent);

    render(
      <ToastProvider>
        <Secrets
          secrets={[existingSecret]}
          agents={[agent]}
          organizations={[{ label: "org-a", namespace: "org-a" }]}
          canOperate={true}
          onSwitchOrg={vi.fn<(ns: string) => void>()}
          onRefresh={vi.fn<() => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(screen.getByText("OpenAI")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: /^Configure$/i }));
    fireEvent.click(screen.getByRole("button", { name: /Attach Secret Set/i }));

    await waitFor(() => expect(configureSpy).toHaveBeenCalledTimes(1));
    expect(upsertSpy).not.toHaveBeenCalled();
  });
});

describe("M-29: Webhooks.tsx shows queued info toast on async delivery retry", () => {
  it("shows 'Delivery retry queued' when retryWebhookDelivery returns HTTP 200 with success=false", async () => {
    const hook: WebhookRecord = {
      id: "wh-1",
      name: "Call Events",
      url: "https://example.com/hook",
      events: ["session.completed"],
      namespace: "org-a",
      isActive: true,
      hasSecret: true,
      createdAt: "2026-11-28T00:00:00Z"
    };
    const delivery: WebhookDeliveryRecord = {
      id: "del-1",
      webhookId: "wh-1",
      eventType: "session.completed",
      statusCode: 502,
      success: false,
      error: "Bad Gateway",
      attempts: 1,
      createdAt: "2026-11-28T00:01:00Z"
    };
    vi.spyOn(api, "listWebhooks").mockResolvedValue([hook]);
    vi.spyOn(api, "listWebhookDeliveries").mockResolvedValue([delivery]);
    vi.spyOn(api, "retryWebhookDelivery").mockResolvedValue({ ...delivery, attempts: 2 });

    render(
      <ToastProvider>
        <Webhooks
          isSystemAdmin={false}
          canOperate={true}
          organizations={[{ label: "org-a", namespace: "org-a" }]}
          onSwitchOrg={vi.fn<(ns: string) => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(screen.getByText("Call Events")).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: /^Logs$/i }));
    await waitFor(() => expect(screen.getByRole("button", { name: /^Retry$/i })).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: /^Retry$/i }));
    await waitFor(() => expect(screen.getByText("Delivery retry queued")).toBeInTheDocument());
    expect(screen.queryByText("Delivery retry failed")).not.toBeInTheDocument();
  });
});

describe("M-30: Sip.tsx splits admin trunk permissions from operator dispatch rules", () => {
  it("fetches only dispatch rules for operators and allows manual Trunk IDs input", async () => {
    const listTrunksSpy = vi.spyOn(api, "listSipTrunks").mockRejectedValue(new Error("403: forbidden"));
    const listOutboundSpy = vi
      .spyOn(api, "listSipOutboundTrunks")
      .mockRejectedValue(new Error("403: forbidden"));
    const listRulesSpy = vi.spyOn(api, "listSipDispatchRules").mockResolvedValue([
      {
        sip_dispatch_rule_id: "SDR_1",
        name: "support-route"
      }
    ]);
    const createRuleSpy = vi
      .spyOn(api, "createSipDispatchRule")
      .mockResolvedValue({ sip_dispatch_rule_id: "SDR_2", name: "sales-route" });

    render(
      <ToastProvider>
        <Sip
          agents={[makeCodeAgent("support-bot", "org-a")]}
          secrets={[]}
          isSystemAdmin={false}
          canAdmin={false}
          canOperate={true}
          organizations={[{ label: "org-a", namespace: "org-a" }]}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(screen.getByText("support-route")).toBeInTheDocument());
    expect(listTrunksSpy).not.toHaveBeenCalled();
    expect(listOutboundSpy).not.toHaveBeenCalled();
    expect(listRulesSpy).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /Inbound Trunk/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Outbound Trunk/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Dispatch Rule$/i }));
    fireEvent.change(screen.getByPlaceholderText("e.g. inbound-support-route"), {
      target: { value: "sales-route" }
    });
    fireEvent.change(screen.getByPlaceholderText("ST_abc123, ST_def456"), {
      target: { value: "ST_111, ST_222" }
    });
    fireEvent.click(screen.getByRole("button", { name: /Create Rule/i }));

    await waitFor(() => expect(createRuleSpy).toHaveBeenCalledTimes(1));
    expect(createRuleSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "sales-route",
        trunkIds: ["ST_111", "ST_222"],
        namespace: "org-a"
      })
    );
  });
});

describe("M-31 #2 & L-21: Organizations.tsx hides unauthorized default org and renders Monthly sessions", () => {
  it("hides the default org card when canUseDefaultNs=false and shows Monthly sessions on quota cards", async () => {
    const quota: OrgQuotaRecord = {
      namespace: "org-a",
      projectName: "acme",
      maxConcurrentSessions: 10,
      maxMonthlyMinutes: 500,
      maxMonthlySessions: 250,
      maxAgents: 5,
      usage: {
        month: "2026-11",
        activeSessions: 2,
        monthlyMinutes: 45,
        monthlySessions: 30,
        agentCount: 1
      }
    };
    vi.spyOn(api, "listProjects").mockResolvedValue([
      {
        id: "proj-1",
        name: "acme",
        namespace: "org-a",
        description: "Acme tenant",
        createdAt: "2026-11-01T00:00:00Z"
      }
    ]);
    vi.spyOn(api, "listOrgQuotas").mockResolvedValue([quota]);

    render(
      <ToastProvider>
        <Organizations
          isSystemAdmin={false}
          canUseDefaultNs={false}
          defaultNamespace="voiceplane-agents"
          agents={[]}
          pods={[]}
          onSwitchOrg={vi.fn<(ns: string) => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(screen.getByText("acme")).toBeInTheDocument());
    expect(screen.queryByText("voiceplane-agents")).not.toBeInTheDocument();
    expect(screen.getByText("Monthly sessions")).toBeInTheDocument();
    expect(screen.getByText("30 / 250")).toBeInTheDocument();
  });
});

describe("M-31 #3: SessionTimelineDrawer gates recording audio playback/download on canOperate", () => {
  it("does not render audio element or wav download link for viewer role", async () => {
    const session: SessionRecord = {
      sessionId: "sess-1234567890",
      agentName: "bot",
      namespace: "org-a",
      podName: "pod-1",
      revision: "rev1234",
      transport: "livekit",
      status: "completed",
      startedAt: "2026-11-28T00:00:00Z",
      durationMs: 4200,
      metadata: {}
    };
    const timeline: SessionTimelineResponse = {
      session,
      summary: {
        totalEvents: 0,
        turnCount: 0,
        toolCallCount: 0,
        toolErrorCount: 0,
        interruptionCount: 0,
        errorCount: 0,
        totalLlmTokens: 0,
        totalTtsChars: 0
      },
      turns: [],
      events: []
    };
    vi.spyOn(api, "getSessionTimeline").mockResolvedValue(timeline);
    vi.spyOn(api, "getSessionRecording").mockResolvedValue({
      sessionId: session.sessionId,
      available: true,
      contentType: "audio/wav",
      sizeBytes: 12000,
      durationMs: 4200,
      audioUrl: "/v1/sessions/sess-1234567890/recording/audio"
    });

    const { rerender } = render(
      <ToastProvider>
        <SessionTimelineDrawer
          session={session}
          canOperate={false}
          onClose={vi.fn<() => void>()}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(screen.getByText("Call Audio Recording")).toBeInTheDocument());
    expect(document.querySelector("audio")).toBeNull();
    expect(screen.queryByRole("link", { name: /Download/i })).not.toBeInTheDocument();
    expect(screen.getByText(/require Operator role or higher/i)).toBeInTheDocument();

    rerender(
      <ToastProvider>
        <SessionTimelineDrawer
          session={session}
          canOperate={true}
          onClose={vi.fn<() => void>()}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
        />
      </ToastProvider>
    );

    expect(document.querySelector("audio")).not.toBeNull();
    expect(screen.getByRole("link", { name: /Download/i })).toBeInTheDocument();
  });
});

describe("M-31 #6: AuditLogs clears refreshing spinner when manual refresh is superseded", () => {
  it("resets refreshing state when a newer non-manual load settles after a manual refresh", async () => {
    let resolveManual: ((v: []) => void) | null = null;
    let calls = 0;
    vi.spyOn(api, "listAuditLogs").mockImplementation(() => {
      calls += 1;
      if (calls === 1) return Promise.resolve([]);
      if (calls === 2) {
        return new Promise<[]>((resolve) => {
          resolveManual = resolve;
        });
      }
      return Promise.resolve([]);
    });

    render(
      <ToastProvider>
        <AuditLogs />
      </ToastProvider>
    );

    const refreshBtn = await screen.findByRole("button", { name: /^Refresh$/i });
    await waitFor(() => expect(calls).toBe(1));

    // Trigger manual refresh (leaves it pending while refreshing=true).
    fireEvent.click(refreshBtn);
    expect(refreshBtn).toBeDisabled();

    // Change filter so a debounced non-manual load supersedes the manual refresh.
    fireEvent.change(screen.getByLabelText("Filter by action"), {
      target: { value: "agent.upsert" }
    });

    await waitFor(() => expect(calls).toBe(3), { timeout: 2000 });
    await waitFor(() => expect(refreshBtn).toBeEnabled());
    expect(resolveManual).toBeTruthy();
  });
});

describe("L-21: AgentRevisionsDrawer clears newCodeError on code edit / template load", () => {
  it("allows staging a code canary after editing or loading a template following getAgentCode failure", async () => {
    const agent = makeCodeAgent("canary-bot", "org-a");
    vi.spyOn(api, "getAgentCode").mockRejectedValue(new Error("503: temporary"));
    vi.spyOn(api, "listAgentRevisions").mockResolvedValue([]);
    vi.spyOn(api, "getAgentCanary").mockResolvedValue({
      agentName: agent.name,
      namespace: agent.namespace,
      active: false,
      stableRevision: agent.revision,
      weight: 0,
      canaryNote: "",
      stableMetrics: {
        totalSessions: 0,
        activeSessions: 0,
        completedSessions: 0,
        errorSessions: 0,
        errorRate: 0,
        avgDurationMs: 0
      },
      canaryMetrics: {
        totalSessions: 0,
        activeSessions: 0,
        completedSessions: 0,
        errorSessions: 0,
        errorRate: 0,
        avgDurationMs: 0
      }
    });
    const updateCanarySpy = vi.spyOn(api, "updateAgentCanary").mockResolvedValue({
      ...agent,
      canaryRevision: "rev9999"
    });

    render(
      <ToastProvider>
        <AgentRevisionsDrawer
          agent={agent}
          canOperate={true}
          onClose={vi.fn<() => void>()}
          onChanged={vi.fn<() => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() =>
      expect(screen.getByText(/Failed to load current bot\.py/i)).toBeInTheDocument()
    );

    const textarea = document.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "async def bot(runner_args):\n    return\n" } });
    expect(screen.queryByText(/Failed to load current bot\.py/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Deploy Canary/i }));
    await waitFor(() => expect(updateCanarySpy).toHaveBeenCalledTimes(1));
  });
});

describe("L-21: Sessions analytics refetches on refreshSeq, not on client filter changes", () => {
  it("does not refetch unfiltered analytics on statusFilter change, but refetches when refreshSeq bumps", async () => {
    vi.spyOn(api, "listSessionsPage").mockResolvedValue({
      rows: [],
      nextCursor: null,
      hasCursorHeader: true
    });
    const analyticsSpy = vi.spyOn(api, "getSessionAnalytics").mockResolvedValue({
      totalSessions: 5,
      activeSessions: 0,
      completedSessions: 5,
      errorSessions: 0,
      avgDurationMs: 2500,
      totalLlmTokens: 100,
      totalTtsChars: 200
    });

    const { rerender } = render(
      <ToastProvider>
        <Sessions
          canOperate={true}
          liveSyncPaused={true}
          pollIntervalMs={4000}
          refreshSeq={0}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
        />
      </ToastProvider>
    );

    await waitFor(() => expect(analyticsSpy).toHaveBeenCalledTimes(1));

    // Switching client status filter must NOT refetch unfiltered analytics.
    fireEvent.click(screen.getByRole("button", { name: /^completed$/i }));
    await waitFor(() =>
      expect(api.listSessionsPage).toHaveBeenCalledWith(
        undefined,
        expect.objectContaining({ status: "completed" })
      )
    );
    expect(analyticsSpy).toHaveBeenCalledTimes(1);

    // Bumping header refreshSeq MUST refetch analytics.
    rerender(
      <ToastProvider>
        <Sessions
          canOperate={true}
          liveSyncPaused={true}
          pollIntervalMs={4000}
          refreshSeq={1}
          onInspectPodLogs={vi.fn<(pod: string, ns: string) => void>()}
        />
      </ToastProvider>
    );
    await waitFor(() => expect(analyticsSpy).toHaveBeenCalledTimes(2));
  });
});

describe("Org admin audit log visibility and namespace scoping", () => {
  it("shows Audit Logs in sidebar navigation for org admins and hides it for operators", () => {
    const adminIds = buildNavGroups({ canOperate: true, canAdmin: true }).flatMap((g) =>
      g.items.map((i) => i.id)
    );
    const opIds = buildNavGroups({ canOperate: true, canAdmin: false }).flatMap((g) =>
      g.items.map((i) => i.id)
    );
    expect(adminIds).toContain("audit");
    expect(opIds).not.toContain("audit");
  });

  it("scopes AuditLogs queries and exports to activeNs for org admins", async () => {
    const listSpy = vi.spyOn(api, "listAuditLogs").mockResolvedValue([]);
    const exportSpy = vi
      .spyOn(api, "exportAuditLogs")
      .mockResolvedValue(new Blob(["id\n"], { type: "text/csv" }));
    const origCreateObjectUrl = URL.createObjectURL;
    const origRevokeObjectUrl = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn<(obj: Blob | MediaSource) => string>(() => "blob:test");
    URL.revokeObjectURL = vi.fn<(url: string) => void>();

    try {
      render(
        <ToastProvider>
          <AuditLogs activeNs="team-a" isSystemAdmin={false} />
        </ToastProvider>
      );

      await waitFor(() =>
        expect(listSpy).toHaveBeenCalledWith(
          expect.objectContaining({ namespace: "team-a" }),
          expect.anything()
        )
      );
      expect(screen.getByText(/scoped to team-a/i)).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: /Export CSV/i }));
      await waitFor(() =>
        expect(exportSpy).toHaveBeenCalledWith(
          "csv",
          expect.objectContaining({ namespace: "team-a" })
        )
      );
    } finally {
      URL.createObjectURL = origCreateObjectUrl;
      URL.revokeObjectURL = origRevokeObjectUrl;
    }
  });
});
