export interface PoolCounts {
  pending: number;
  warm: number;
  active: number;
  draining: number;
  total: number;
}

export type TransportName = "livekit" | "daily" | "websocket" | "smallwebrtc" | "sip" | "moq";
export type TelephonyProviderName =
  | "twilio"
  | "telnyx"
  | "plivo"
  | "exotel"
  | "vonage"
  | "jambonz"
  | "genesys";

export interface AgentTransportsSpec {
  default: TransportName;
  /** Targets a session-token caller may transfer to (exact, or prefix ending in `*`). */
  transferAllowlist?: string[];
  livekit?: {
    enabled?: boolean;
    url?: string | null;
    internalUrl?: string | null;
    secretRef?: string | null;
  };
  daily?: { enabled?: boolean; apiUrl?: string | null; secretRef?: string | null };
  websocket?: { enabled?: boolean; telephonyProviders?: string[] };
  smallwebrtc?: {
    enabled?: boolean;
    iceServers?: Array<Record<string, unknown>>;
    internalIceServers?: Array<Record<string, unknown>>;
    secretRef?: string | null;
    iceCredentialsUrl?: string | null;
    iceProvider?: string | null;
  };
  sip?: {
    enabled?: boolean;
    domain?: string | null;
    user?: string | null;
    transport?: "udp" | "tcp" | "tls" | string;
    secretRef?: string | null;
    allowSessionOverrides?: boolean;
  };
  moq?: {
    enabled?: boolean;
    relayUrl?: string | null;
    internalRelayUrl?: string | null;
    verifySsl?: boolean;
    allowSessionOverrides?: boolean;
  };
}

export interface CanarySpec {
  revision: string;
  weight: number;
  image: string;
  imagePullPolicy?: "Always" | "IfNotPresent" | "Never" | null;
  imagePullSecrets?: string[] | null;
  command?: string[] | null;
  args?: string[] | null;
  runnerPort?: number | null;
  agentProfile?: string | null;
  resources?: Record<string, unknown> | null;
  secretRefs?: string[] | null;
  env?: Array<{ name: string; value: string }> | null;
  codeConfigMap?: string | null;
  codeSha256?: string | null;
  note?: string;
}

export interface AgentObservabilitySpec {
  enableOtel?: boolean;
  otlpEndpoint?: string | null;
  /** Store user/bot transcript text in the Call Session Viewer (off by default). */
  captureTranscripts?: boolean;
  /** Store tool-call arguments and results in the Call Session Viewer (off by default). */
  captureToolPayloads?: boolean;
  /** Opt-in automatic call audio recording (runner WAV capture + optional LiveKit Egress). */
  autoRecord?: boolean;
}

export type ObservabilitySpec = AgentObservabilitySpec;

export interface AgentSpec {
  image: string;
  imagePullPolicy?: "Always" | "IfNotPresent" | "Never" | null;
  imagePullSecrets?: string[];
  command?: string[] | null;
  args?: string[] | null;
  runnerPort?: number;
  agentProfile: string;
  resources?: Record<string, unknown> | null;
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
  transports: AgentTransportsSpec;
  secretRefs: string[];
  env?: Array<{ name: string; value: string }>;
  nodeSelector?: Record<string, string>;
  tolerations?: Array<Record<string, unknown>>;
  serviceAccountName?: string | null;
  codeConfigMap?: string | null;
  codeSha256?: string | null;
  observability?: AgentObservabilitySpec;
  secretDigests?: Record<string, string>;
  rolloutNonce?: string | null;
  canary?: CanarySpec | null;
}

export type VoiceAgentSpec = AgentSpec;

export interface RevisionMetricsSummary {
  totalSessions: number;
  activeSessions: number;
  completedSessions: number;
  errorSessions: number;
  errorRate: number;
  avgDurationMs: number;
  avgTtfbMs?: number | null;
}

export interface AgentRevisionRecord {
  id: string;
  namespace: string;
  agentName: string;
  revision: string;
  revisionNumber: number;
  image: string;
  agentProfile: string;
  codeSha256?: string | null;
  hasBotCode: boolean;
  createdBy?: string | null;
  note: string;
  isRollback: boolean;
  isCurrent: boolean;
  isCanary: boolean;
  createdAt: string;
  spec: Record<string, unknown>;
  metrics: RevisionMetricsSummary;
}

export interface CanaryStatusResponse {
  agentName: string;
  namespace: string;
  active: boolean;
  stableRevision: string;
  canaryRevision?: string | null;
  weight: number;
  canaryImage?: string | null;
  canaryNote: string;
  stableMetrics: RevisionMetricsSummary;
  canaryMetrics: RevisionMetricsSummary;
}

export interface OrgUsageSummary {
  month: string;
  activeSessions: number;
  monthlyMinutes: number;
  monthlySessions: number;
  agentCount: number;
}

export interface OrgQuotaRecord {
  namespace: string;
  projectName?: string | null;
  maxConcurrentSessions?: number | null;
  maxMonthlyMinutes?: number | null;
  maxMonthlySessions?: number | null;
  maxAgents?: number | null;
  usage: OrgUsageSummary;
  updatedAt?: string | null;
}

export interface ScimTokenRecord {
  id: string;
  name: string;
  tokenPrefix: string;
  createdBy?: string | null;
  createdAt: string;
  lastUsedAt?: string | null;
  expiresAt?: string | null;
  revokedAt?: string | null;
  isRevoked: boolean;
  /** Tenants this token may provision into; ["*"] = cluster-wide (also every pre-scoping token). */
  allowedNamespaces?: string[];
}

export interface ScimTokenCreated extends ScimTokenRecord {
  token: string;
}

export interface AgentCodeResponse {
  agentName: string;
  namespace: string;
  configMap: string;
  code: string;
  sha256: string;
}

export interface AgentResponse {
  name: string;
  namespace: string;
  revision: string;
  canaryRevision?: string | null;
  phase: string;
  statusMessage?: string | null;
  spec: AgentSpec;
  counts: PoolCounts;
  createdAt?: string | null;
  generation?: number | null;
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
  /** Kubernetes is deleting the pod; `state` keeps its last pool state. */
  terminating?: boolean;
  waitingReason?: string | null;
  waitingMessage?: string | null;
}

/** Pool state to show: a pod being deleted reads "terminating", unless it still serves (or
 * drains) a call, where its pool state says more. */
export function podDisplayState(pod: PodSummary): string {
  return pod.terminating && pod.state !== "active" && pod.state !== "draining"
    ? "terminating"
    : pod.state;
}

export type SessionStatus = "active" | "completed" | "error" | "cancelled" | "timeout" | (string & {});

export interface SessionRecord {
  sessionId: string;
  agentName: string;
  namespace: string;
  podName: string;
  revision: string;
  transport: string;
  status: SessionStatus;
  exitReason?: string | null;
  startedAt: string;
  endedAt?: string | null;
  durationMs?: number | null;
  metadata: Record<string, unknown>;
}

export interface SessionPageResponse {
  rows: SessionRecord[];
  /** Opaque microsecond cursor from `X-Next-Cursor` when the gateway signals another page. */
  nextCursor: string | null;
  /** True when the response carried an `X-Next-Cursor` header (even if empty). */
  hasCursorHeader: boolean;
}

export interface SipInboundTrunkRecord {
  sip_trunk_id?: string;
  sipTrunkId?: string;
  name?: string;
  numbers?: string[];
  allowed_addresses?: string[];
  allowedAddresses?: string[];
  auth_username?: string;
  metadata?: string | Record<string, unknown>;
}

export interface SipOutboundTrunkRecord {
  sip_trunk_id?: string;
  sipTrunkId?: string;
  name?: string;
  address?: string;
  transport?: string | number;
  numbers?: string[];
  auth_username?: string;
  metadata?: string | Record<string, unknown>;
}

export interface SipDispatchRuleRecord {
  sip_dispatch_rule_id?: string;
  sipDispatchRuleId?: string;
  name?: string;
  trunk_ids?: string[];
  trunkIds?: string[];
  rule?: {
    dispatchRuleIndividual?: { roomPrefix?: string; pin?: string };
    dispatch_rule_individual?: { room_prefix?: string; pin?: string };
  };
  room_config?: {
    agents?: Array<{ agent_name?: string; agentName?: string }>;
  };
  roomConfig?: {
    agents?: Array<{ agent_name?: string; agentName?: string }>;
  };
  metadata?: string | Record<string, unknown>;
}

export interface SessionEventRecord {
  id: string;
  sessionId: string;
  seq: number;
  timestamp: string;
  offsetMs: number;
  durationMs?: number | null;
  turnIndex?: number | null;
  category:
    | "lifecycle"
    | "speech"
    | "transcript"
    | "llm"
    | "tool"
    | "metric"
    | "interruption"
    | "dtmf"
    | "error"
    | string;
  eventType: string;
  actor: "system" | "user" | "bot" | "tool" | string;
  title: string;
  text?: string | null;
  status: "ok" | "in_progress" | "error" | "cancelled" | string;
  payload: Record<string, unknown>;
}

export interface SessionTurnSummary {
  turnIndex: number;
  startedAtMs: number;
  endedAtMs?: number | null;
  durationMs?: number | null;
  userText?: string | null;
  botText?: string | null;
  interrupted: boolean;
  toolCalls: number;
  sttMs?: number | null;
  llmTtfbMs?: number | null;
  toolMs?: number | null;
  ttsTtfbMs?: number | null;
  totalLatencyMs?: number | null;
}

export interface SessionTimelineSummary {
  totalEvents: number;
  turnCount: number;
  toolCallCount: number;
  toolErrorCount: number;
  interruptionCount: number;
  errorCount: number;
  avgLlmTtfbMs?: number | null;
  avgTtsTtfbMs?: number | null;
  totalLlmTokens: number;
  totalTtsChars: number;
}

export interface SessionTimelineResponse {
  session: SessionRecord;
  summary: SessionTimelineSummary;
  turns: SessionTurnSummary[];
  events: SessionEventRecord[];
}

export interface SessionRecordingInfoResponse {
  sessionId: string;
  available: boolean;
  contentType?: string | null;
  sizeBytes?: number | null;
  durationMs?: number | null;
  audioUrl?: string | null;
  egressIds?: string[];
}

export interface SessionTransferRequest {
  transferTo: string;
  mode?: "cold" | "warm";
  playDialtone?: boolean;
  participantIdentity?: string;
  headers?: Record<string, string>;
}

export interface SessionTransferResponse {
  sessionId: string;
  transferred: boolean;
  mode: string;
  transferTo: string;
  provider: string;
}

export interface SipTrunkCreateRequest {
  name: string;
  numbers: string[];
  allowedAddresses?: string[];
  authUsername?: string;
  authPassword?: string;
  namespace?: string;
}

export interface SipOutboundTrunkCreateRequest {
  name: string;
  address: string;
  numbers?: string[];
  transport?: "udp" | "tcp" | "tls";
  authUsername?: string;
  authPassword?: string;
  namespace?: string;
}

export interface SipDispatchRuleCreateRequest {
  name: string;
  roomPrefix: string;
  trunkIds: string[];
  agentName?: string | null;
  namespace?: string;
  pin?: string | null;
}

export interface OutboundDialRequest {
  toNumber: string;
  fromNumber?: string;
  provider?: "livekit_sip" | "twilio" | "telnyx" | "sip";
  sipTrunkId?: string;
  secretRef?: string;
  recordSession?: boolean;
  body?: Record<string, unknown>;
}

export interface OutboundDialResponse {
  sessionId?: string | null;
  agentName: string;
  namespace: string;
  provider: string;
  toNumber: string;
  fromNumber?: string | null;
  callId?: string | null;
  roomName?: string | null;
  status: string;
}

export interface SecretSetSummary {
  name: string;
  namespace: string;
  type: string;
  keys: string[];
  createdAt?: string | null;
  managed?: boolean;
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
  defaultRunnerImage?: string;
}

export interface StartSessionResponse {
  sessionId: string;
  agentName: string;
  transport: string;
  podName: string;
  revision: string;
  releaseTrack?: "stable" | "canary";
  livekitUrl?: string | null;
  livekitToken?: string | null;
  roomName?: string | null;
  dailyRoom?: string | null;
  dailyToken?: string | null;
  wsUrl?: string | null;
  wsToken?: string | null;
  offerUrl?: string | null;
  whipUrl?: string | null;
  iceServers?: RTCIceServer[] | null;
  sipUri?: string | null;
  sipDomain?: string | null;
  sipTransport?: string | null;
  moqRelayUrl?: string | null;
  moqNamespace?: string | null;
  moqParticipantId?: string | null;
  moqPeerId?: string | null;
  // Bearer token for the per-session proxy (/v1/public/{agent}/sessions/{sid}/...)
  sessionToken?: string | null;
}

export interface AuthConfig {
  authMode: "optional" | "enforced";
  authRequired: boolean;
  localLoginEnabled: boolean;
  oauth2Enabled: boolean;
  oauth2ProviderName?: string | null;
  oauth2LoginUrl?: string | null;
  samlEnabled?: boolean;
  samlProviderName?: string | null;
  samlLoginUrl?: string | null;
  samlMetadataUrl?: string | null;
  samlAcsUrl?: string | null;
  scimEnabled?: boolean;
  scimBaseUrl?: string | null;
  gatewayPublicUrl?: string | null;
}

export type UserRole = "system_admin" | "admin" | "operator" | "viewer";

export interface CurrentUser {
  id: string;
  email: string;
  name: string;
  role: UserRole;
  authType: string;
  authProvider?: string;
  allowedNamespaces?: string[];
}

export type AuthUser = CurrentUser;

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
  externalId?: string | null;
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
  ownerUserId?: string | null;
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
  category: "llm" | "realtime" | "stt" | "tts" | "avatar" | "transport";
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
  attempts?: number;
  createdAt: string;
}

export type WebhookDeliveryResponse = WebhookDeliveryRecord;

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
  p50TtfbMs?: number | null;
  p95TtfbMs?: number | null;
  avgTtfaMs?: number | null;
  p50TtfaMs?: number | null;
  p95TtfaMs?: number | null;
  totalLlmTokens: number;
  totalTtsChars: number;
}

export type SessionAnalyticsResponse = SessionAnalytics;

function readStoredNamespace(): string {
  try {
    return window.localStorage.getItem("voiceplane_active_namespace") || "voiceplane-agents";
  } catch {
    return "voiceplane-agents";
  }
}

let activeNamespace: string = readStoredNamespace();

export function getActiveNamespace(): string {
  return activeNamespace;
}

export function setActiveNamespace(ns: string): void {
  activeNamespace = ns || "voiceplane-agents";
  try {
    window.localStorage.setItem("voiceplane_active_namespace", activeNamespace);
  } catch {
    // Storage unavailable in strict privacy modes
  }
}

function withNs(path: string, ns?: string): string {
  const target = ns || activeNamespace;
  if (!target) return path;
  const sep = path.includes("?") ? "&" : "?";
  return `${path}${sep}namespace=${encodeURIComponent(target)}`;
}

// Browser auth is cookie-only (HttpOnly session cookie). Bearer keys are never read from
// localStorage; the only Bearer credential the dashboard sends is the per-session token
// returned by startSession, for the session proxy (see sendSmallWebRtcOffer).
function authHeaders(_isPublic = false): Record<string, string> {
  return { "Content-Type": "application/json" };
}

function sessionProxyInit(
  method: string,
  payload: unknown,
  sessionToken?: string | null
): RequestInit {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (sessionToken) {
    headers.Authorization = `Bearer ${sessionToken}`;
  }
  // The session proxy does not accept the dashboard cookie; never send it there.
  return { method, credentials: "omit", headers, body: JSON.stringify(payload) };
}

export function formatApiError(err: unknown): string {
  const raw = err instanceof Error ? err.message : String(err ?? "Unknown error");
  return raw.replace(/^Error:\s*/i, "").replace(/^\d{3}:\s*/, "");
}

function parseErrorText(res: Response, txt: string): string {
  let msg = txt || res.statusText || "Request failed";
  try {
    const parsed = JSON.parse(txt);
    if (typeof parsed.error === "string") {
      msg = parsed.error;
    } else if (typeof parsed.detail === "string") {
      msg = parsed.detail;
    } else if (Array.isArray(parsed.detail)) {
      msg = parsed.detail
        .map((d: { loc?: unknown[]; msg?: string }) => {
          const loc = Array.isArray(d.loc) ? d.loc.slice(1).join(".") : "";
          return loc ? `${loc}: ${d.msg || "invalid value"}` : d.msg || "invalid value";
        })
        .join("; ");
    }
  } catch {
    // keep raw text
  }
  return `${res.status}: ${msg}`;
}

async function req<T>(url: string, init?: RequestInit, isPublic = false): Promise<T> {
  const res = await fetch(url, {
    credentials: "include",
    ...init,
    headers: {
      ...authHeaders(isPublic),
      ...init?.headers
    }
  });
  if (!res.ok) {
    const txt = await res.text();
    throw new Error(parseErrorText(res, txt));
  }
  return (await res.json()) as T;
}

export function getSessionRecordingAudioUrl(sessionId: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/recording/audio`;
}

export const api = {
  // Auth
  getAuthConfig: () => req<AuthConfig>("/auth/config"),
  getAuthMe: () => req<AuthMeResponse>("/auth/me"),
  login: (email: string, password: string) =>
    req<{ user: UserRecord }>("/auth/login", {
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

  // SCIM 2.0 Tokens (system_admin)
  listScimTokens: () => req<ScimTokenRecord[]>("/v1/admin/scim-tokens"),
  createScimToken: (payload: {
    name: string;
    expiresInDays?: number | null;
    allowedNamespaces?: string[] | null;
  }) =>
    req<ScimTokenCreated>("/v1/admin/scim-tokens", {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  revokeScimToken: (tokenId: string) =>
    req<ScimTokenRecord>(`/v1/admin/scim-tokens/${encodeURIComponent(tokenId)}`, {
      method: "DELETE"
    }),

  // Organization Usage Quotas
  listOrgQuotas: (signal?: AbortSignal) =>
    req<OrgQuotaRecord[]>("/v1/quotas", signal ? { signal } : undefined),
  getOrgQuota: (namespace: string) =>
    req<OrgQuotaRecord>(`/v1/quotas/${encodeURIComponent(namespace)}`),
  updateOrgQuota: (
    namespace: string,
    payload: {
      maxConcurrentSessions: number | null;
      maxMonthlyMinutes: number | null;
      maxMonthlySessions: number | null;
      maxAgents: number | null;
    }
  ) =>
    req<OrgQuotaRecord>(`/v1/quotas/${encodeURIComponent(namespace)}`, {
      method: "PUT",
      body: JSON.stringify(payload)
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
  listProjects: (signal?: AbortSignal) =>
    req<ProjectRecord[]>("/v1/projects", signal ? { signal } : undefined),
  createProject: (payload: { name: string; namespace: string; description?: string }) =>
    req<ProjectRecord>("/v1/projects", { method: "POST", body: JSON.stringify(payload) }),
  deleteProject: (id: string) =>
    req<{ deleted: boolean; namespaceDeleted?: boolean }>(
      `/v1/projects/${encodeURIComponent(id)}`,
      { method: "DELETE" }
    ),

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
  retryWebhookDelivery: (webhookId: string, deliveryId: string) =>
    req<WebhookDeliveryRecord>(
      `/v1/webhooks/${encodeURIComponent(webhookId)}/deliveries/${encodeURIComponent(deliveryId)}/retry`,
      { method: "POST" }
    ),
  deleteWebhook: (id: string) =>
    req<{ deleted: boolean }>(`/v1/webhooks/${encodeURIComponent(id)}`, { method: "DELETE" }),

  getSessionAnalytics: (signal?: AbortSignal) =>
    req<SessionAnalytics>(withNs("/v1/sessions/analytics"), signal ? { signal } : undefined),

  // Audit Logs
  listAuditLogs: (
    params?: { action?: string; actor?: string; namespace?: string; limit?: number },
    signal?: AbortSignal
  ) => {
    const q = new URLSearchParams();
    if (params?.action) q.set("action", params.action);
    if (params?.actor) q.set("actor", params.actor);
    if (params?.namespace && params.namespace !== "*") q.set("namespace", params.namespace);
    if (params?.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return req<AuditLogEntry[]>(`/v1/audit-logs${qs ? `?${qs}` : ""}`, signal ? { signal } : undefined);
  },
  exportAuditLogs: async (
    format: "csv" | "json",
    params?: { action?: string; actor?: string; namespace?: string }
  ): Promise<Blob> => {
    const q = new URLSearchParams({ format });
    if (params?.action) q.set("action", params.action);
    if (params?.actor) q.set("actor", params.actor);
    if (params?.namespace && params.namespace !== "*") q.set("namespace", params.namespace);
    const res = await fetch(`/v1/audit-logs/export?${q.toString()}`, {
      credentials: "include",
      headers: authHeaders(false)
    });
    if (!res.ok) throw new Error(parseErrorText(res, await res.text()));
    return await res.blob();
  },

  // AI Providers (LLM / STT / TTS / On-Prem / Transport)
  listProviders: (signal?: AbortSignal) =>
    req<ProviderPreset[]>(withNs("/v1/providers"), signal ? { signal } : undefined),
  discoverProviderModels: (
    providerId: string,
    payload: { apiKey?: string; baseUrl?: string; secretSetName?: string },
    namespace?: string
  ) =>
    req<ProviderDiscoverModelsResponse>(
      withNs(`/v1/providers/${encodeURIComponent(providerId)}/models`, namespace),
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
    req<{
      secretSet: SecretSetSummary | null;
      attachedAgent: string | null;
      newRevision: string | null;
    }>(withNs("/v1/providers/configure", namespace), {
      method: "POST",
      body: JSON.stringify(payload)
    }),

  // Cluster & Agents
  getOverview: (signal?: AbortSignal) =>
    req<ClusterOverview>(withNs("/v1/overview"), signal ? { signal } : undefined),
  listAgents: (signal?: AbortSignal) =>
    req<AgentResponse[]>(withNs("/v1/agents"), signal ? { signal } : undefined),
  upsertAgent: (
    name: string,
    spec: Partial<AgentSpec> & { image: string },
    namespace?: string,
    opts?: {
      botCode?: string;
      clearBotCode?: boolean;
      note?: string;
      expectedGeneration?: number;
    }
  ) =>
    req<AgentResponse>("/v1/agents", {
      method: "POST",
      body: JSON.stringify({
        name,
        namespace: namespace || activeNamespace,
        spec,
        ...(opts?.botCode !== undefined ? { botCode: opts.botCode } : {}),
        ...(opts?.clearBotCode ? { clearBotCode: true } : {}),
        ...(opts?.note ? { note: opts.note } : {}),
        ...(opts?.expectedGeneration != null
          ? { expectedGeneration: opts.expectedGeneration }
          : {})
      })
    }),
  getAgentCode: (name: string, namespace?: string, signal?: AbortSignal) =>
    req<AgentCodeResponse>(
      withNs(`/v1/agents/${encodeURIComponent(name)}/code`, namespace),
      signal ? { signal } : undefined
    ),
  listAgentRevisions: (name: string, namespace?: string, signal?: AbortSignal) =>
    req<AgentRevisionRecord[]>(
      withNs(`/v1/agents/${encodeURIComponent(name)}/revisions`, namespace),
      signal ? { signal } : undefined
    ),
  rollbackAgent: (name: string, revision: string, note = "", namespace?: string) =>
    req<AgentResponse>(withNs(`/v1/agents/${encodeURIComponent(name)}/rollback`, namespace), {
      method: "POST",
      body: JSON.stringify({ revision, note })
    }),
  getAgentCanary: (name: string, namespace?: string, signal?: AbortSignal) =>
    req<CanaryStatusResponse>(
      withNs(`/v1/agents/${encodeURIComponent(name)}/canary`, namespace),
      signal ? { signal } : undefined
    ),
  updateAgentCanary: (
    name: string,
    payload: {
      weight: number;
      revision?: string | null;
      spec?: (Partial<AgentSpec> & { image: string }) | null;
      botCode?: string | null;
      note?: string;
    },
    namespace?: string
  ) =>
    req<AgentResponse>(withNs(`/v1/agents/${encodeURIComponent(name)}/canary`, namespace), {
      method: "PUT",
      body: JSON.stringify(payload)
    }),
  promoteAgentCanary: (name: string, namespace?: string) =>
    req<AgentResponse>(
      withNs(`/v1/agents/${encodeURIComponent(name)}/canary/promote`, namespace),
      { method: "POST" }
    ),
  restartAgent: (name: string, namespace?: string) =>
    req<AgentResponse>(withNs(`/v1/agents/${encodeURIComponent(name)}/restart`, namespace), {
      method: "POST"
    }),
  scaleAgent: (name: string, minAgents: number, maxAgents: number, namespace?: string) =>
    req<AgentResponse>(withNs(`/v1/agents/${encodeURIComponent(name)}/scale`, namespace), {
      method: "PATCH",
      body: JSON.stringify({ minAgents, maxAgents })
    }),
  dialoutAgent: (agentName: string, body: OutboundDialRequest, namespace?: string) =>
    req<OutboundDialResponse>(
      withNs(`/v1/agents/${encodeURIComponent(agentName)}/dialout`, namespace),
      {
        method: "POST",
        body: JSON.stringify(body)
      }
    ),
  deleteAgent: (name: string, namespace?: string) =>
    req<{ deleted: boolean }>(withNs(`/v1/agents/${encodeURIComponent(name)}`, namespace), {
      method: "DELETE"
    }),
  listPods: (agentName?: string, namespace?: string, signal?: AbortSignal) =>
    req<PodSummary[]>(
      withNs(agentName ? `/v1/agents/${encodeURIComponent(agentName)}/pods` : "/v1/pods", namespace),
      signal ? { signal } : undefined
    ),
  getPodLogs: async (
    podName: string,
    tail = 200,
    namespace?: string,
    signal?: AbortSignal
  ): Promise<string> => {
    const res = await fetch(
      withNs(`/v1/pods/${encodeURIComponent(podName)}/logs?tail=${tail}`, namespace),
      {
        credentials: "include",
        headers: authHeaders(false),
        ...(signal ? { signal } : {})
      }
    );
    const txt = await res.text();
    if (!res.ok) throw new Error(parseErrorText(res, txt));
    return txt;
  },
  /**
   * Fetch one page of sessions along with the gateway's `X-Next-Cursor` header.
   * Newer gateways return `X-Next-Cursor` and accept `?cursor=` (exact microsecond keyset).
   * Older gateways ignore `cursor`/`search`/`before`, so callers fall back gracefully.
   */
  listSessionsPage: async (
    agent?: string,
    opts?: {
      status?: string;
      search?: string;
      cursor?: string;
      before?: string;
      limit?: number;
      signal?: AbortSignal;
    }
  ): Promise<SessionPageResponse> => {
    const q = new URLSearchParams();
    if (agent) q.set("agent", agent);
    if (opts?.status) q.set("status", opts.status);
    if (opts?.search) q.set("search", opts.search);
    if (opts?.cursor) q.set("cursor", opts.cursor);
    else if (opts?.before) q.set("before", opts.before);
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    const res = await fetch(withNs(`/v1/sessions${qs ? `?${qs}` : ""}`), {
      credentials: "include",
      headers: authHeaders(false),
      ...(opts?.signal ? { signal: opts.signal } : {})
    });
    if (!res.ok) {
      const txt = await res.text();
      throw new Error(parseErrorText(res, txt));
    }
    const rows = (await res.json()) as SessionRecord[];
    const rawCursor = res.headers.get("X-Next-Cursor");
    return {
      rows,
      nextCursor: rawCursor?.trim() || null,
      hasCursorHeader: rawCursor !== null
    };
  },
  /**
   * `search` (substring of session id / agent / pod), `cursor` (opaque `X-Next-Cursor`
   * token), and `before` (legacy `<startedAtMs>:<sessionId>` cursor) are newer gateway
   * params; older gateways ignore them, so callers must cope.
   */
  listSessions: (
    agent?: string,
    opts?: {
      status?: string;
      search?: string;
      cursor?: string;
      before?: string;
      limit?: number;
      signal?: AbortSignal;
    }
  ) => api.listSessionsPage(agent, opts).then((page) => page.rows),
  getSession: (sessionId: string, signal?: AbortSignal) =>
    req<SessionRecord>(
      `/v1/sessions/${encodeURIComponent(sessionId)}`,
      signal ? { signal } : undefined
    ),
  getSessionTimeline: (sessionId: string, signal?: AbortSignal) =>
    req<SessionTimelineResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/timeline`,
      signal ? { signal } : undefined
    ),
  getSessionRecording: (sessionId: string, signal?: AbortSignal) =>
    req<SessionRecordingInfoResponse>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/recording`,
      signal ? { signal } : undefined
    ),
  getSessionRecordingAudioUrl,
  transferSession: (sessionId: string, body: SessionTransferRequest) =>
    req<SessionTransferResponse>(`/v1/sessions/${encodeURIComponent(sessionId)}/transfer`, {
      method: "POST",
      body: JSON.stringify(body)
    }),
  sendSessionDtmf: (sessionId: string, digits: string) =>
    req<Record<string, unknown>>(`/v1/sessions/${encodeURIComponent(sessionId)}/dtmf`, {
      method: "POST",
      body: JSON.stringify({ digits })
    }),
  stopSession: (sessionId: string) =>
    req<{ stopped: boolean }>(`/v1/sessions/${encodeURIComponent(sessionId)}/stop`, {
      method: "POST"
    }),
  stopSessionKeepalive: (sessionId: string) => {
    void fetch(`/v1/sessions/${encodeURIComponent(sessionId)}/stop`, {
      method: "POST",
      credentials: "include",
      keepalive: true,
      headers: authHeaders(false)
    }).catch(() => {});
  },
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

  // LiveKit SIP Inbound/Outbound Trunks & Dispatch Rules
  listSipTrunks: (namespace?: string, signal?: AbortSignal) =>
    req<SipInboundTrunkRecord[]>(
      withNs("/v1/sip/trunks", namespace),
      signal ? { signal } : undefined
    ),
  createSipTrunk: (payload: SipTrunkCreateRequest) =>
    req<SipInboundTrunkRecord>(withNs("/v1/sip/trunks", payload.namespace || undefined), {
      method: "POST",
      body: JSON.stringify(payload)
    }),
  deleteSipTrunk: (trunkId: string, namespace?: string) =>
    req<Record<string, unknown>>(
      withNs(`/v1/sip/trunks/${encodeURIComponent(trunkId)}`, namespace),
      { method: "DELETE" }
    ),
  listSipOutboundTrunks: (namespace?: string, signal?: AbortSignal) =>
    req<SipOutboundTrunkRecord[]>(
      withNs("/v1/sip/outbound-trunks", namespace),
      signal ? { signal } : undefined
    ),
  createSipOutboundTrunk: (payload: SipOutboundTrunkCreateRequest) =>
    req<SipOutboundTrunkRecord>(
      withNs("/v1/sip/outbound-trunks", payload.namespace || undefined),
      {
        method: "POST",
        body: JSON.stringify(payload)
      }
    ),
  deleteSipOutboundTrunk: (trunkId: string, namespace?: string) =>
    req<Record<string, unknown>>(
      withNs(`/v1/sip/outbound-trunks/${encodeURIComponent(trunkId)}`, namespace),
      { method: "DELETE" }
    ),
  listSipDispatchRules: (namespace?: string, signal?: AbortSignal) =>
    req<SipDispatchRuleRecord[]>(
      withNs("/v1/sip/dispatch-rules", namespace),
      signal ? { signal } : undefined
    ),
  createSipDispatchRule: (payload: SipDispatchRuleCreateRequest) =>
    req<SipDispatchRuleRecord>(
      withNs("/v1/sip/dispatch-rules", payload.namespace || undefined),
      {
        method: "POST",
        body: JSON.stringify(payload)
      }
    ),
  deleteSipDispatchRule: (ruleId: string, namespace?: string) =>
    req<Record<string, unknown>>(
      withNs(`/v1/sip/dispatch-rules/${encodeURIComponent(ruleId)}`, namespace),
      { method: "DELETE" }
    ),

  listSecrets: (namespace?: string, includeExternal = false, signal?: AbortSignal) => {
    const base = withNs("/v1/secrets", namespace);
    const url = includeExternal
      ? `${base}${base.includes("?") ? "&" : "?"}includeExternal=true`
      : base;
    return req<SecretSetSummary[]>(url, signal ? { signal } : undefined);
  },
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
    transport: TransportName,
    body: Record<string, unknown> = {},
    namespace?: string,
    extra: Record<string, unknown> = {}
  ) =>
    req<StartSessionResponse>(
      withNs(`/v1/public/${encodeURIComponent(agentName)}/start`, namespace),
      {
        method: "POST",
        body: JSON.stringify({
          transport,
          createLiveKitRoom: transport === "livekit",
          createDailyRoom: transport === "daily",
          body,
          ...extra
        })
      },
      true
    ),
  sendSmallWebRtcOffer: (
    offerUrl: string,
    payload: { sdp: string; type: string; pc_id?: string },
    sessionToken?: string | null
  ) => {
    const path = offerUrl.startsWith("http")
      ? new URL(offerUrl).pathname + new URL(offerUrl).search
      : offerUrl;
    return req<{ sdp: string; type: RTCSdpType; pc_id?: string }>(
      path,
      sessionProxyInit("POST", payload, sessionToken),
      true
    );
  },
  patchSmallWebRtcCandidates: (
    offerUrl: string,
    payload: {
      pc_id: string;
      candidates: Array<{ candidate: string; sdp_mid: string; sdp_mline_index: number }>;
    },
    sessionToken?: string | null
  ) => {
    const path = offerUrl.startsWith("http")
      ? new URL(offerUrl).pathname + new URL(offerUrl).search
      : offerUrl;
    return req<{ status: string }>(
      path,
      sessionProxyInit("PATCH", payload, sessionToken),
      true
    );
  },
  previewTelephonyWebhook: async (
    agentName: string,
    provider: TelephonyProviderName,
    namespace?: string
  ): Promise<{ body: string; contentType: string }> => {
    const org = namespace || activeNamespace || "voiceplane-agents";
    const res = await fetch(
      `/v1/public/webhooks/${encodeURIComponent(org)}/${encodeURIComponent(agentName)}/${encodeURIComponent(provider)}`,
      {
        method: "POST",
        credentials: "include",
        headers: authHeaders(true)
      }
    );
    const body = await res.text();
    if (!res.ok) {
      throw new Error(parseErrorText(res, body));
    }
    return { body, contentType: res.headers.get("content-type") || "text/plain" };
  }
};
