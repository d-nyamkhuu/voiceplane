export interface PoolCounts {
  pending: number;
  warm: number;
  active: number;
  draining: number;
  total: number;
}

export interface AgentSpec {
  image: string;
  imagePullPolicy: string;
  agentProfile: string;
  scaling: {
    minAgents: number;
    maxAgents: number;
    cooldownSeconds: number;
    reusePolicy: "Never" | "Cooldown";
    coldStartTimeoutSeconds: number;
  };
  session: {
    maxDurationSeconds: number;
    idleTimeoutSeconds: number;
    drainGracePeriodSeconds: number;
  };
  transports: {
    default: "livekit" | "daily" | "websocket" | "smallwebrtc";
  };
  secretRefs: string[];
  imagePullSecrets?: string[];
  env?: Array<{ name: string; value: string }>;
}

export interface AgentResponse {
  name: string;
  namespace: string;
  revision: string;
  phase: string;
  spec: AgentSpec;
  counts: PoolCounts;
  createdAt?: string | null;
}

export interface PodSummary {
  name: string;
  namespace: string;
  agentName: string;
  revision: string;
  state: string;
  podIp?: string | null;
  sessionId?: string | null;
  ready: boolean;
  phase: string;
  createdAt?: string | null;
  nodeName?: string | null;
}

export interface SessionRecord {
  sessionId: string;
  agentName: string;
  namespace: string;
  podName: string;
  revision: string;
  transport: string;
  status: string;
  exitReason?: string | null;
  startedAt: string;
  endedAt?: string | null;
  durationMs?: number | null;
  metadata: Record<string, unknown>;
}

export interface SecretSetSummary {
  name: string;
  namespace: string;
  type: string;
  keys: string[];
  createdAt?: string | null;
}

export interface ClusterOverview {
  totalAgents: number;
  totalPods: number;
  warmPods: number;
  activePods: number;
  drainingPods: number;
  pendingPods: number;
  activeSessions: number;
  totalSessions: number;
  livekitEnabled: boolean;
  livekitUrl?: string | null;
}

export interface StartSessionResponse {
  sessionId: string;
  agentName: string;
  transport: string;
  podName: string;
  revision: string;
  livekitUrl?: string | null;
  livekitToken?: string | null;
  roomName?: string | null;
  dailyRoom?: string | null;
  dailyToken?: string | null;
  wsUrl?: string | null;
  wsToken?: string | null;
  offerUrl?: string | null;
}

export interface AuthConfig {
  authMode: "optional" | "enforced";
  authRequired: boolean;
  localLoginEnabled: boolean;
  oauth2Enabled: boolean;
  oauth2ProviderName?: string | null;
  oauth2LoginUrl?: string | null;
}

export type UserRole = "system_admin" | "admin" | "operator" | "viewer";

export interface CurrentUser {
  id: string;
  email: string;
  name: string;
  role: UserRole;
  authType: string;
  allowedNamespaces?: string[];
}

export interface AuthMeResponse {
  authenticated: boolean;
  authMode: string;
  defaultNamespace?: string;
  user: CurrentUser;
}

export interface UserRecord {
  id: string;
  email: string;
  name: string;
  role: UserRole;
  authProvider: string;
  isActive: boolean;
  allowedNamespaces?: string[];
  createdAt: string;
  lastLoginAt?: string | null;
}

export interface ApiKeyRecord {
  id: string;
  name: string;
  keyType: "public" | "private";
  keyPrefix: string;
  role: UserRole;
  allowedNamespaces?: string[];
  createdBy?: string | null;
  createdAt: string;
  lastUsedAt?: string | null;
  expiresAt?: string | null;
  revokedAt?: string | null;
  isRevoked: boolean;
}

export interface ApiKeyCreated extends ApiKeyRecord {
  key: string;
}

export interface ProviderPreset {
  id: string;
  name: string;
  category: "llm" | "stt" | "tts" | "transport";
  description: string;
  docsUrl: string;
  defaultBaseUrl?: string | null;
  baseUrlEnvVar?: string | null;
  supportsModelDiscovery?: boolean;
  namespace?: string | null;
  secretFields: Array<{
    envVar: string;
    label: string;
    placeholder: string;
    required: boolean;
    configured: boolean;
  }>;
  configFields: Array<{
    envVar: string;
    label: string;
    default: string;
    placeholder?: string;
    kind?: "url" | "model" | "text";
    options: string[];
  }>;
  configured: boolean;
}

export interface ProviderDiscoverModelsResponse {
  providerId: string;
  endpoint: string;
  ok: boolean;
  latencyMs: number;
  models: Array<{ id: string; label?: string | null }>;
  error?: string | null;
}

export interface WebhookDeliveryRecord {
  id: string;
  webhookId: string;
  eventType: string;
  statusCode?: number | null;
  success: boolean;
  error?: string | null;
  createdAt: string;
}

export interface AuditLogEntry {
  id: string;
  timestamp: string;
  actorEmail: string;
  actorRole: string;
  authType: string;
  action: string;
  resourceType: string;
  resourceId?: string | null;
  ipAddress?: string | null;
  outcome: string;
  details: Record<string, unknown>;
}

export interface ProjectRecord {
  id: string;
  name: string;
  namespace: string;
  description: string;
  createdAt: string;
}

export interface WebhookRecord {
  id: string;
  name: string;
  url: string;
  events: string[];
  namespace: string;
  isActive: boolean;
  hasSecret: boolean;
  createdAt: string;
}

export interface WebhookCreated extends WebhookRecord {
  secret: string;
}

export interface SessionAnalytics {
  totalSessions: number;
  activeSessions: number;
  completedSessions: number;
  errorSessions: number;
  avgDurationMs: number;
  avgTtfbMs?: number | null;
  avgTtfaMs?: number | null;
  totalLlmTokens: number;
  totalTtsChars: number;
}

let activeNamespace: string = localStorage.getItem("pipecat_active_namespace") || "pipecat-agents";

export function getActiveNamespace(): string {
  return activeNamespace;
}

export function setActiveNamespace(ns: string): void {
  activeNamespace = ns || "pipecat-agents";
  localStorage.setItem("pipecat_active_namespace", activeNamespace);
}

function withNs(path: string, ns?: string): string {
  const target = ns || activeNamespace;
  if (!target) return path;
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}namespace=${encodeURIComponent(target)}`;
}

function authHeaders(isPublic = false): Record<string, string> {
  const key = localStorage.getItem(isPublic ? "pipecat_public_key" : "pipecat_private_key") || "";
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (key) {
    headers.Authorization = `Bearer ${key}`;
  }
  return headers;
}

async function req<T>(url: string, init?: RequestInit, isPublic = false): Promise<T> {
  const res = await fetch(url, {
    credentials: "include",
    ...init,
    headers: {
      ...authHeaders(isPublic),
      ...(init?.headers || {})
    }
  });
  if (!res.ok) {
    const txt = await res.text();
    let msg = txt;
    try {
      const parsed = JSON.parse(txt);
      msg = parsed.error || parsed.detail || txt;
    } catch {
      // keep raw text
    }
    throw new Error(`${res.status}: ${msg}`);
  }
  return (await res.json()) as T;
}

export const api = {
  // Auth
  getAuthConfig: () => req<AuthConfig>("/auth/config"),
  getAuthMe: () => req<AuthMeResponse>("/auth/me"),
  login: (email: string, password: string) =>
    req<{ accessToken: string; user: UserRecord }>("/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password })
    }),
  logout: () => req<{ loggedOut: boolean }>("/auth/logout", { method: "POST" }),
  changePassword: (currentPassword: string, newPassword: string) =>
    req<{ changed: boolean }>("/auth/change-password", {
      method: "POST",
      body: JSON.stringify({ currentPassword, newPassword })
    }),

  // Users (Admin RBAC)
  listUsers: () => req<UserRecord[]>("/v1/admin/users"),
  createUser: (payload: {
    email: string;
    name: string;
    password: string;
    role: string;
    allowedNamespaces?: string[];
  }) =>
    req<UserRecord>("/v1/admin/users", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  updateUser: (
    userId: string,
    payload: {
      name?: string;
      role?: string;
      isActive?: boolean;
      password?: string;
      allowedNamespaces?: string[];
    }
  ) =>
    req<UserRecord>(`/v1/admin/users/${encodeURIComponent(userId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload)
    }),
  deleteUser: (userId: string) =>
    req<{ deleted: boolean }>(`/v1/admin/users/${encodeURIComponent(userId)}`, {
      method: "DELETE"
    }),

  // API Keys CRUD
  listApiKeys: () => req<ApiKeyRecord[]>("/v1/api-keys"),
  createApiKey: (payload: {
    name: string;
    keyType: "public" | "private";
    role: string;
    expiresInDays?: number | null;
    allowedNamespaces?: string[];
  }) =>
    req<ApiKeyCreated>("/v1/api-keys", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  revokeApiKey: (keyId: string) =>
    req<ApiKeyRecord>(`/v1/api-keys/${encodeURIComponent(keyId)}`, { method: "DELETE" }),

  // Projects & Signed Webhooks & Analytics
  listProjects: () => req<ProjectRecord[]>("/v1/projects"),
  createProject: (payload: { name: string; namespace: string; description?: string }) =>
    req<ProjectRecord>("/v1/projects", { method: "POST", body: JSON.stringify(payload) }),
  deleteProject: (id: string) =>
    req<{ deleted: boolean }>(`/v1/projects/${encodeURIComponent(id)}`, { method: "DELETE" }),

  listWebhooks: () => req<WebhookRecord[]>(withNs("/v1/webhooks")),
  createWebhook: (payload: { name: string; url: string; events: string[]; namespace?: string }) =>
    req<WebhookCreated>("/v1/webhooks", { method: "POST", body: JSON.stringify(payload) }),
  testWebhook: (id: string) =>
    req<{ success: boolean; statusCode?: number; error?: string }>(
      `/v1/webhooks/${encodeURIComponent(id)}/test`,
      { method: "POST" }
    ),
  listWebhookDeliveries: (id: string, limit = 25) =>
    req<WebhookDeliveryRecord[]>(
      `/v1/webhooks/${encodeURIComponent(id)}/deliveries?limit=${limit}`
    ),
  deleteWebhook: (id: string) =>
    req<{ deleted: boolean }>(`/v1/webhooks/${encodeURIComponent(id)}`, { method: "DELETE" }),

  getSessionAnalytics: () => req<SessionAnalytics>(withNs("/v1/sessions/analytics")),

  // Audit Logs
  listAuditLogs: (params?: { action?: string; actor?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (params?.action) q.set("action", params.action);
    if (params?.actor) q.set("actor", params.actor);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return req<AuditLogEntry[]>(`/v1/audit-logs${qs ? `?${qs}` : ""}`);
  },
  exportAuditLogs: async (format: "csv" | "json"): Promise<Blob> => {
    const res = await fetch(`/v1/audit-logs/export?format=${format}`, {
      credentials: "include",
      headers: authHeaders(false)
    });
    if (!res.ok) throw new Error(`${res.status}: ${await res.text()}`);
    return await res.blob();
  },

  // AI Providers (LLM / STT / TTS / On-Prem / Transport)
  listProviders: () => req<ProviderPreset[]>(withNs("/v1/providers")),
  discoverProviderModels: (
    providerId: string,
    payload: { apiKey?: string; baseUrl?: string; secretSetName?: string }
  ) =>
    req<ProviderDiscoverModelsResponse>(
      withNs(`/v1/providers/${encodeURIComponent(providerId)}/models`),
      {
        method: "POST",
        body: JSON.stringify(payload)
      }
    ),
  configureProvider: (
    payload: {
      secretSetName: string;
      secrets: Record<string, string>;
      attachToAgent?: string | null;
      agentEnv?: Record<string, string>;
    },
    namespace?: string
  ) =>
    req<{ secretSet: SecretSetSummary | null; attachedAgent: string | null; newRevision: string | null }>(
      withNs("/v1/providers/configure", namespace),
      {
        method: "POST",
        body: JSON.stringify(payload)
      }
    ),

  // Cluster & Agents
  getOverview: () => req<ClusterOverview>(withNs("/v1/overview")),
  listAgents: () => req<AgentResponse[]>(withNs("/v1/agents")),
  upsertAgent: (
    name: string,
    spec: Partial<AgentSpec> & { image: string },
    namespace?: string
  ) =>
    req<AgentResponse>("/v1/agents", {
      method: "POST",
      body: JSON.stringify({
        name,
        namespace: namespace || (activeNamespace === "*" ? "pipecat-agents" : activeNamespace),
        spec
      })
    }),
  scaleAgent: (name: string, minAgents: number, maxAgents: number, namespace?: string) =>
    req<AgentResponse>(withNs(`/v1/agents/${encodeURIComponent(name)}/scale`, namespace), {
      method: "PATCH",
      body: JSON.stringify({ minAgents, maxAgents })
    }),
  deleteAgent: (name: string, namespace?: string) =>
    req<{ deleted: boolean }>(withNs(`/v1/agents/${encodeURIComponent(name)}`, namespace), {
      method: "DELETE"
    }),
  listPods: (agentName?: string, namespace?: string) =>
    req<PodSummary[]>(
      withNs(agentName ? `/v1/agents/${encodeURIComponent(agentName)}/pods` : "/v1/pods", namespace)
    ),
  getPodLogs: async (podName: string, tail = 200, namespace?: string): Promise<string> => {
    const res = await fetch(
      withNs(`/v1/pods/${encodeURIComponent(podName)}/logs?tail=${tail}`, namespace),
      {
        credentials: "include",
        headers: authHeaders(false)
      }
    );
    if (!res.ok) throw new Error(await res.text());
    return await res.text();
  },
  listSessions: (agent?: string) =>
    req<SessionRecord[]>(
      withNs(agent ? `/v1/sessions?agent=${encodeURIComponent(agent)}` : "/v1/sessions")
    ),
  stopSession: (sessionId: string) =>
    req<{ stopped: boolean }>(`/v1/sessions/${encodeURIComponent(sessionId)}/stop`, {
      method: "POST"
    }),
  startSessionRecording: (sessionId: string, audioOnly = true) =>
    req<Record<string, unknown>>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recording/start?audio_only=${audioOnly}`,
      { method: "POST" }
    ),
  stopSessionRecording: (sessionId: string, egressId: string) =>
    req<Record<string, unknown>>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recording/${encodeURIComponent(egressId)}/stop`,
      { method: "POST" }
    ),
  // LiveKit SIP Trunks & Dispatch Rules
  listSipTrunks: () => req<Array<Record<string, unknown>>>("/v1/sip/trunks"),
  createSipTrunk: (payload: {
    name: string;
    numbers: string[];
    allowedAddresses?: string[];
  }) =>
    req<Record<string, unknown>>("/v1/sip/trunks", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  deleteSipTrunk: (trunkId: string) =>
    req<Record<string, unknown>>(`/v1/sip/trunks/${encodeURIComponent(trunkId)}`, {
      method: "DELETE"
    }),
  listSipDispatchRules: () => req<Array<Record<string, unknown>>>("/v1/sip/dispatch-rules"),
  createSipDispatchRule: (payload: {
    name: string;
    roomPrefix: string;
    trunkIds: string[];
    agentName?: string | null;
  }) =>
    req<Record<string, unknown>>("/v1/sip/dispatch-rules", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  deleteSipDispatchRule: (ruleId: string) =>
    req<Record<string, unknown>>(`/v1/sip/dispatch-rules/${encodeURIComponent(ruleId)}`, {
      method: "DELETE"
    }),
  listSecrets: () => req<SecretSetSummary[]>(withNs("/v1/secrets")),
  upsertSecret: (name: string, data: Record<string, string>, namespace?: string) =>
    req<SecretSetSummary>(withNs("/v1/secrets", namespace), {
      method: "POST",
      body: JSON.stringify({ name, data })
    }),
  upsertImagePullSecret: (
    payload: {
      name: string;
      server: string;
      username: string;
      password: string;
    },
    namespace?: string
  ) =>
    req<SecretSetSummary>(withNs("/v1/secrets/image-pull", namespace), {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  deleteSecret: (name: string, namespace?: string) =>
    req<{ deleted: boolean }>(withNs(`/v1/secrets/${encodeURIComponent(name)}`, namespace), {
      method: "DELETE"
    }),
  startSession: (
    agentName: string,
    transport: "livekit" | "websocket" | "daily" | "smallwebrtc",
    body: Record<string, unknown> = {},
    namespace?: string
  ) =>
    req<StartSessionResponse>(
      withNs(`/v1/public/${encodeURIComponent(agentName)}/start`, namespace),
      {
        method: "POST",
        body: JSON.stringify({
          transport,
          createLiveKitRoom: transport === "livekit",
          createDailyRoom: transport === "daily",
          body
        })
      },
      true
    )
};
