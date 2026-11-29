"""Public (Pipecat Cloud-compatible) and Private Control Plane API schemas."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from voiceplane_common.constants import TransportType
from voiceplane_common.crd import PoolCounts, VoiceAgentSpec
from voiceplane_common.transfer import normalize_transfer_target

# RFC 1123 DNS label: Kubernetes object and namespace names.
DNS_LABEL_PATTERN = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"
DnsLabel = Annotated[str, Field(pattern=DNS_LABEL_PATTERN, max_length=63)]


class StartSessionRequest(BaseModel):
    """Pipecat Cloud-compatible POST /v1/public/{agent_name}/start request payload."""

    createDailyRoom: bool = False
    dailyRoomProperties: dict[str, Any] | None = None
    createLiveKitRoom: bool = False
    livekitRoomName: str | None = None
    livekitParticipantIdentity: str | None = None
    # SIP direct (Pipecat SIPTransport / baresip) fields
    sipUser: str | None = None
    sipDomain: str | None = None
    sipPassword: str | None = None
    sipTransport: str | None = None  # udp | tcp | tls
    sipDialoutUri: str | None = None
    # MOQ (Media over QUIC / WebTransport) fields
    moqRelayUrl: str | None = None
    moqNamespace: str | None = None
    moqVerifySsl: bool | None = None
    # Generic WebRTC / SmallWebRTC per-session STUN/TURN override
    iceServers: list[dict[str, Any]] | None = None
    transport: TransportType | None = None
    recordSession: bool | None = None
    body: dict[str, Any] = Field(default_factory=dict)

    @field_validator("transport", mode="before")
    @classmethod
    def _normalize_transport_alias(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() in ("webrtc", "whip"):
            return TransportType.SMALLWEBRTC
        return value


class StartSessionResponse(BaseModel):
    """Pipecat Cloud-compatible /start response extended with all Pipecat transports."""

    sessionId: str
    agentName: str
    transport: TransportType
    podName: str
    revision: str
    releaseTrack: Literal["stable", "canary"] = "stable"
    # Session-scoped bearer credential for the session proxy (offerUrl / whipUrl / bot RPC).
    # Send as "Authorization: Bearer <sessionToken>"; dashboard cookies are not accepted there.
    sessionToken: str | None = None
    # LiveKit fields
    livekitUrl: str | None = None
    livekitToken: str | None = None
    roomName: str | None = None
    # Daily fields (Pipecat Cloud compatibility)
    dailyRoom: str | None = None
    dailyToken: str | None = None
    # WebSocket fields
    wsUrl: str | None = None
    wsToken: str | None = None
    # SmallWebRTC / Generic WebRTC fields
    offerUrl: str | None = None
    whipUrl: str | None = None
    iceServers: list[dict[str, Any]] | None = None
    # SIP fields
    sipUri: str | None = None
    sipDomain: str | None = None
    sipTransport: str | None = None
    # MOQ (Media over QUIC) fields
    moqRelayUrl: str | None = None
    moqNamespace: str | None = None
    moqParticipantId: str | None = None
    moqPeerId: str | None = None


class ActivatePodRequest(BaseModel):
    """Internal Gateway -> Runner pod activation payload."""

    sessionId: str
    agentName: str
    transport: TransportType
    body: dict[str, Any] = Field(default_factory=dict)
    # Call Session Viewer capture opt-ins from spec.observability (C1)
    captureTranscripts: bool = False
    captureToolPayloads: bool = False
    recordAudio: bool = False
    # LiveKit
    livekitUrl: str | None = None
    livekitToken: str | None = None
    roomName: str | None = None
    # Daily
    dailyRoom: str | None = None
    dailyToken: str | None = None
    # WebSocket / Telephony
    wsToken: str | None = None
    telephonyProvider: str | None = None
    callData: dict[str, Any] | None = None
    # SmallWebRTC
    iceServers: list[dict[str, Any]] | None = None
    # SIP direct
    sipUser: str | None = None
    sipDomain: str | None = None
    sipPassword: str | None = None
    sipTransport: str | None = None
    sipDialoutUri: str | None = None
    # MOQ (Media over QUIC)
    moqRelayUrl: str | None = None
    moqNamespace: str | None = None
    moqParticipantId: str | None = None
    moqPeerId: str | None = None
    moqVerifySsl: bool = True
    moqServe: bool = False
    # Watchdog / callbacks
    maxDurationSeconds: int = 3600
    idleTimeoutSeconds: int = 300
    gatewayCallbackUrl: str | None = None
    callbackToken: str | None = None
    # Per-session secret the gateway presents on every proxied media/RPC request (M3)
    sessionAccessToken: str | None = None


class SessionCompletionRequest(BaseModel):
    """Internal Runner -> Gateway completion callback."""

    podName: str = Field(..., max_length=253)
    status: Literal["completed", "error", "timeout", "cancelled"] = "completed"
    exitReason: str | None = Field(default=None, max_length=1024)
    metrics: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metrics")
    @classmethod
    def _bound_metrics(cls, value: dict[str, Any]) -> dict[str, Any]:
        # Runner metrics are tenant-controlled: keep them small and flat.
        if len(value) > 64:
            raise ValueError("metrics may contain at most 64 keys")
        if len(json.dumps(value, default=str)) > 16384:
            raise ValueError("metrics payload is too large")
        return value


SessionEventCategory = Literal[
    "lifecycle",
    "speech",
    "transcript",
    "llm",
    "tool",
    "metric",
    "interruption",
    "dtmf",
    "error",
]


class SessionEventInput(BaseModel):
    """Single timestamped call-timeline event emitted by a Pipecat runner observer."""

    seq: int | None = Field(default=None, ge=0)
    timestamp: datetime | None = None
    offsetMs: int = Field(default=0, ge=0, le=86_400_000)
    durationMs: int | None = Field(default=None, ge=0, le=86_400_000)
    turnIndex: int | None = Field(default=None, ge=0, le=100_000)
    category: SessionEventCategory = "lifecycle"
    eventType: str = Field(..., min_length=1, max_length=64)
    actor: Literal["system", "user", "bot", "tool"] = "system"
    title: str = Field(..., min_length=1, max_length=256)
    text: str | None = Field(default=None, max_length=8192)
    status: Literal["ok", "in_progress", "error", "cancelled"] = "ok"
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("payload")
    @classmethod
    def _bound_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > 64:
            raise ValueError("event payload may contain at most 64 keys")
        if len(json.dumps(value, default=str)) > 16384:
            raise ValueError("event payload is too large")
        return value


class SessionEventsBatchRequest(BaseModel):
    """Internal Runner -> Gateway batched call-timeline event ingestion."""

    podName: str = Field(..., max_length=253)
    events: list[SessionEventInput] = Field(..., min_length=1, max_length=200)


class SessionEventResponse(BaseModel):
    id: str
    sessionId: str
    seq: int
    timestamp: datetime
    offsetMs: int
    durationMs: int | None = None
    turnIndex: int | None = None
    category: str
    eventType: str
    actor: str
    title: str
    text: str | None = None
    status: str = "ok"
    payload: dict[str, Any] = Field(default_factory=dict)


class SessionTurnSummary(BaseModel):
    turnIndex: int
    startedAtMs: int
    endedAtMs: int | None = None
    durationMs: int | None = None
    userText: str | None = None
    botText: str | None = None
    interrupted: bool = False
    toolCalls: int = 0
    sttMs: float | None = None
    llmTtfbMs: float | None = None
    toolMs: float | None = None
    ttsTtfbMs: float | None = None
    totalLatencyMs: float | None = None


class SessionTimelineSummary(BaseModel):
    totalEvents: int = 0
    turnCount: int = 0
    toolCallCount: int = 0
    toolErrorCount: int = 0
    interruptionCount: int = 0
    errorCount: int = 0
    avgLlmTtfbMs: float | None = None
    avgTtsTtfbMs: float | None = None
    totalLlmTokens: int = 0
    totalTtsChars: int = 0


class SessionTimelineResponse(BaseModel):
    session: SessionRecordResponse
    summary: SessionTimelineSummary
    turns: list[SessionTurnSummary] = Field(default_factory=list)
    events: list[SessionEventResponse] = Field(default_factory=list)


class VoiceAgentSpecInput(VoiceAgentSpec):
    """Request-side VoiceAgentSpec allowing an empty image when inline botCode is provided."""

    image: str = Field(
        default="",
        description="Container image for the Pipecat bot (may be empty when botCode is provided)",
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_voice_agent_spec(cls, value: Any) -> Any:
        if isinstance(value, VoiceAgentSpec) and not isinstance(value, cls):
            return value.model_dump()
        return value


class AgentUpsertRequest(BaseModel):
    name: DnsLabel
    namespace: str | None = None
    spec: VoiceAgentSpecInput
    expectedGeneration: int | None = Field(
        default=None,
        description=(
            "The agent's `generation` from when this spec was read. When set, the deploy fails "
            "with 409 if someone changed the spec since, instead of overwriting their change."
        ),
    )
    botCode: str | None = Field(
        default=None,
        description="Optional Python bot.py source code mounted via managed ConfigMap (<= 256 KiB)",
    )
    clearBotCode: bool = Field(
        default=False,
        description="Set true when switching an agent from inline bot.py back to a custom image",
    )
    note: str = Field(
        default="",
        max_length=512,
        description="Optional deployment note recorded in revision history",
    )

    @model_validator(mode="after")
    def _require_image_or_bot_code(self) -> AgentUpsertRequest:
        if not self.spec.image.strip() and not (self.botCode or "").strip():
            raise ValueError("spec.image must be non-empty when botCode is not provided")
        return self


class RevisionMetricsSummary(BaseModel):
    totalSessions: int = 0
    activeSessions: int = 0
    completedSessions: int = 0
    errorSessions: int = 0
    errorRate: float = 0.0
    avgDurationMs: float = 0.0
    avgTtfbMs: float | None = None


class AgentRevisionResponse(BaseModel):
    id: str
    namespace: str
    agentName: str
    revision: str
    revisionNumber: int
    image: str
    agentProfile: str
    codeSha256: str | None = None
    hasBotCode: bool = False
    createdBy: str | None = None
    note: str = ""
    isRollback: bool = False
    isCurrent: bool = False
    isCanary: bool = False
    createdAt: datetime
    spec: dict[str, Any] = Field(default_factory=dict)
    metrics: RevisionMetricsSummary = Field(default_factory=RevisionMetricsSummary)


class AgentRollbackRequest(BaseModel):
    revision: str = Field(..., min_length=1, max_length=64)
    note: str = Field(default="", max_length=512)


class AgentCanaryRequest(BaseModel):
    weight: int = Field(..., ge=0, le=100)
    revision: str | None = Field(
        default=None,
        max_length=64,
        description="Existing revision hash or ID to target for canary traffic",
    )
    spec: VoiceAgentSpecInput | None = Field(
        default=None,
        description="Optional new spec to deploy directly as a canary revision",
    )
    botCode: str | None = Field(
        default=None,
        description="Optional inline bot.py source code for a new canary revision",
    )
    note: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def _require_image_or_bot_code(self) -> AgentCanaryRequest:
        if (
            self.spec is not None
            and not self.spec.image.strip()
            and not (self.botCode or "").strip()
        ):
            raise ValueError("spec.image must be non-empty when botCode is not provided")
        return self


class CanaryStatusResponse(BaseModel):
    agentName: str
    namespace: str
    active: bool = False
    stableRevision: str
    canaryRevision: str | None = None
    weight: int = 0
    canaryImage: str | None = None
    canaryNote: str = ""
    stableMetrics: RevisionMetricsSummary = Field(default_factory=RevisionMetricsSummary)
    canaryMetrics: RevisionMetricsSummary = Field(default_factory=RevisionMetricsSummary)


class AgentCodeResponse(BaseModel):
    agentName: str
    namespace: str
    configMap: str
    code: str
    sha256: str


class AgentScaleRequest(BaseModel):
    minAgents: int = Field(..., ge=0, le=100)
    maxAgents: int = Field(..., ge=1, le=500)


class AgentRestartRequest(BaseModel):
    note: str = Field(default="", max_length=512)


class PodSummary(BaseModel):
    name: str
    namespace: str
    agentName: str
    revision: str
    state: str
    podIp: str | None = None
    sessionId: str | None = None
    ready: bool = False
    phase: str = "Pending"
    createdAt: str | None = None
    nodeName: str | None = None
    # The pod has a deletionTimestamp: Kubernetes is shutting it down (its `state` label keeps
    # the last pool state, e.g. a draining pod finishing its call).
    terminating: bool = False
    waitingReason: str | None = None
    waitingMessage: str | None = None


class AgentResponse(BaseModel):
    name: str
    namespace: str
    revision: str
    canaryRevision: str | None = None
    phase: str
    statusMessage: str | None = None
    spec: VoiceAgentSpec
    counts: PoolCounts
    createdAt: str | None = None
    # metadata.generation: send it back as ``expectedGeneration`` on a whole-spec deploy to
    # get a 409 instead of silently overwriting a concurrent spec change.
    generation: int | None = None


class SessionRecordResponse(BaseModel):
    sessionId: str
    agentName: str
    namespace: str
    podName: str
    revision: str
    transport: str
    status: str
    exitReason: str | None = None
    startedAt: datetime
    endedAt: datetime | None = None
    durationMs: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SecretSetUpsertRequest(BaseModel):
    name: DnsLabel
    data: dict[str, str] = Field(default_factory=dict)


class ImagePullSecretRequest(BaseModel):
    name: DnsLabel
    server: str = Field(..., min_length=1)
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)
    email: str | None = None


class SecretSetSummary(BaseModel):
    name: str
    namespace: str
    type: str
    keys: list[str]
    createdAt: str | None = None
    managed: bool = True


class ClusterOverviewResponse(BaseModel):
    totalAgents: int
    totalPods: int
    warmPods: int
    activePods: int
    drainingPods: int
    pendingPods: int
    activeSessions: int
    totalSessions: int
    livekitEnabled: bool
    livekitUrl: str | None = None
    defaultRunnerImage: str = "ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0"


# ---------- Auth, Users (RBAC), API Keys & AI Providers ----------


class UserResponse(BaseModel):
    id: str
    email: str
    name: str
    role: str  # system_admin | admin | operator | viewer
    authProvider: str  # local | oauth2 | saml | scim
    allowedNamespaces: list[str] = Field(default_factory=lambda: ["*"])
    isActive: bool
    externalId: str | None = None
    createdAt: datetime
    lastLoginAt: datetime | None = None


# Deliberately simple: one "@", no whitespace/control characters, bounded length (M10).
EMAIL_PATTERN = r"^[^@\s\x00-\x1f]{1,64}@[^@\s\x00-\x1f]{1,190}$"
MIN_PASSWORD_LENGTH = 12


class UserCreateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255, pattern=EMAIL_PATTERN)
    name: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=MIN_PASSWORD_LENGTH, max_length=128)
    role: str = Field(default="operator", pattern=r"^(system_admin|admin|operator|viewer)$")
    allowedNamespaces: list[str] | None = None


class UserUpdateRequest(BaseModel):
    name: str | None = None
    role: str | None = Field(default=None, pattern=r"^(system_admin|admin|operator|viewer)$")
    allowedNamespaces: list[str] | None = None
    isActive: bool | None = None
    password: str | None = Field(default=None, min_length=MIN_PASSWORD_LENGTH, max_length=128)


class LocalLoginRequest(BaseModel):
    email: str = Field(..., max_length=255, pattern=EMAIL_PATTERN)
    password: str = Field(..., max_length=128)


class AuthConfigResponse(BaseModel):
    authMode: str  # optional | enforced
    authRequired: bool
    localLoginEnabled: bool
    oauth2Enabled: bool
    oauth2ProviderName: str | None = None
    oauth2LoginUrl: str | None = None
    samlEnabled: bool = False
    samlProviderName: str | None = None
    samlLoginUrl: str | None = None
    samlMetadataUrl: str | None = None
    samlAcsUrl: str | None = None
    scimEnabled: bool = True
    scimBaseUrl: str | None = None
    gatewayPublicUrl: str | None = None


class ScimTokenCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    expiresInDays: int | None = Field(default=None, ge=1, le=3650)
    # Tenants this IdP may provision into (S9). Omitted = the SCIM default namespace only;
    # ["*"] (explicit) = every tenant.
    allowedNamespaces: list[str] | None = Field(default=None, max_length=100)


class ScimTokenResponse(BaseModel):
    id: str
    name: str
    tokenPrefix: str
    createdBy: str | None = None
    createdAt: datetime
    lastUsedAt: datetime | None = None
    expiresAt: datetime | None = None
    revokedAt: datetime | None = None
    isRevoked: bool = False
    allowedNamespaces: list[str] = Field(default_factory=lambda: ["*"])


class ScimTokenCreatedResponse(ScimTokenResponse):
    """Returned ONCE on creation; includes the full plaintext SCIM bearer token."""

    token: str


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    keyType: str = Field(default="public", pattern=r"^(public|private)$")
    role: str = Field(default="operator", pattern=r"^(system_admin|admin|operator|viewer)$")
    allowedNamespaces: list[str] | None = None
    expiresInDays: int | None = Field(default=None, ge=1, le=3650)


class ApiKeyResponse(BaseModel):
    id: str
    name: str
    keyType: str  # public | private
    keyPrefix: str
    role: str
    allowedNamespaces: list[str] = Field(default_factory=lambda: ["*"])
    createdBy: str | None = None
    # User account whose access the key derives from (A2). ``None`` only for keys minted by a
    # static env credential; such keys are owned by whoever controls that credential.
    ownerUserId: str | None = None
    createdAt: datetime
    lastUsedAt: datetime | None = None
    expiresAt: datetime | None = None
    revokedAt: datetime | None = None
    isRevoked: bool = False


class ApiKeyCreatedResponse(ApiKeyResponse):
    """Returned ONCE on creation; includes the full plaintext secret key."""

    key: str


class ProviderSecretField(BaseModel):
    envVar: str
    label: str
    placeholder: str = ""
    required: bool = True
    configured: bool = False


class ProviderConfigField(BaseModel):
    envVar: str
    label: str
    default: str = ""
    placeholder: str = ""
    kind: str = "text"  # url | model | text
    options: list[str] = Field(default_factory=list)


class ProviderPresetResponse(BaseModel):
    id: str
    name: str
    category: str  # llm | stt | tts | transport
    description: str
    docsUrl: str
    defaultBaseUrl: str | None = None
    baseUrlEnvVar: str | None = None
    supportsModelDiscovery: bool = False
    secretFields: list[ProviderSecretField]
    configFields: list[ProviderConfigField] = Field(default_factory=list)
    configured: bool = False
    namespace: str | None = None


class ProviderConfigureRequest(BaseModel):
    secretSetName: DnsLabel = "ai-provider-secrets"
    secrets: dict[str, str] = Field(default_factory=dict)
    attachToAgent: str | None = None
    agentEnv: dict[str, str] = Field(default_factory=dict)


class ProviderDiscoverModelsRequest(BaseModel):
    apiKey: str | None = None
    baseUrl: str | None = None
    secretSetName: str | None = None


class ProviderDiscoveredModel(BaseModel):
    id: str
    label: str | None = None


class ProviderDiscoverModelsResponse(BaseModel):
    providerId: str
    endpoint: str
    ok: bool = True
    latencyMs: int = 0
    models: list[ProviderDiscoveredModel] = Field(default_factory=list)
    error: str | None = None


class ChangePasswordRequest(BaseModel):
    currentPassword: str = Field(..., min_length=1)
    newPassword: str = Field(..., min_length=MIN_PASSWORD_LENGTH, max_length=128)


class SipTrunkCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    numbers: list[str] = Field(default_factory=list)
    allowedAddresses: list[str] = Field(default_factory=list)
    authUsername: str | None = None
    authPassword: str | None = None
    namespace: str | None = None


class SipOutboundTrunkCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    address: str = Field(..., min_length=1, max_length=255)
    numbers: list[str] = Field(default_factory=list)
    transport: str = Field(default="udp", pattern=r"^(udp|tcp|tls)$")
    authUsername: str | None = None
    authPassword: str | None = None
    namespace: str | None = None


class SipDispatchRuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    # No "_": gateway rooms are named "<namespace>_<room>", so a prefix containing the separator
    # could be shaped to match another tenant's rooms.
    roomPrefix: str = Field(default="sip-", min_length=1, max_length=48, pattern=r"^[A-Za-z0-9-]+$")
    trunkIds: list[str] = Field(default_factory=list)
    agentName: str | None = None
    namespace: str | None = None
    pin: str | None = None


class OutboundDialRequest(BaseModel):
    toNumber: str = Field(..., min_length=2, max_length=128)
    fromNumber: str | None = Field(default=None, max_length=64)
    provider: Literal["livekit_sip", "twilio", "telnyx", "sip"] = "livekit_sip"
    sipTrunkId: str | None = None
    secretRef: str | None = None
    recordSession: bool | None = None
    body: dict[str, Any] = Field(default_factory=dict)


class OutboundDialResponse(BaseModel):
    sessionId: str | None = None
    agentName: str
    namespace: str
    provider: str
    toNumber: str
    fromNumber: str | None = None
    callId: str | None = None
    roomName: str | None = None
    status: str = "dialing"


# Call-transfer targets: E.164 (optionally ``tel:``-prefixed), a short dialable extension, or a
# ``sip:``/``sips:`` URI. Anything else (free text, ``http:``, header injection) is rejected so a
# transfer can never be pointed at an arbitrary dial string.
class SessionTransferRequest(BaseModel):
    transferTo: str = Field(..., min_length=2, max_length=256)
    mode: Literal["cold", "warm"] = "cold"
    playDialtone: bool = False
    participantIdentity: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("transferTo")
    @classmethod
    def _validate_transfer_to(cls, value: str) -> str:
        return normalize_transfer_target(value)


class SessionTransferResponse(BaseModel):
    sessionId: str
    transferred: bool = True
    mode: str = "cold"
    transferTo: str
    provider: str


class SessionDtmfRequest(BaseModel):
    digits: str = Field(..., min_length=1, max_length=32, pattern=r"^[0-9A-D*#wW]+$")


class SessionRecordingInfoResponse(BaseModel):
    sessionId: str
    available: bool = False
    contentType: str | None = None
    sizeBytes: int | None = None
    durationMs: int | None = None
    audioUrl: str | None = None
    egressIds: list[str] = Field(default_factory=list)


class AuditLogResponse(BaseModel):
    id: str
    timestamp: datetime
    actorEmail: str
    actorRole: str
    authType: str
    action: str
    resourceType: str
    resourceId: str | None = None
    ipAddress: str | None = None
    outcome: str = "success"
    details: dict[str, Any] = Field(default_factory=dict)


class ProjectCreateRequest(BaseModel):
    name: DnsLabel
    namespace: DnsLabel
    description: str = ""


class ProjectResponse(BaseModel):
    id: str
    name: str
    namespace: str
    description: str = ""
    createdAt: datetime


class WebhookCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    url: str = Field(..., pattern=r"^https?://.+")
    events: list[str] = Field(
        default_factory=lambda: [
            "session.started",
            "session.completed",
            "session.error",
            "pool.saturated_429",
            "agent.deployed",
        ]
    )
    namespace: str = "*"
    secret: str | None = None


class WebhookResponse(BaseModel):
    id: str
    name: str
    url: str
    events: list[str]
    namespace: str
    isActive: bool
    hasSecret: bool = True
    createdAt: datetime


class WebhookCreatedResponse(WebhookResponse):
    secret: str


class WebhookDeliveryResponse(BaseModel):
    id: str
    webhookId: str
    eventType: str
    statusCode: int | None = None
    success: bool
    error: str | None = None
    attempts: int = 1
    createdAt: datetime


class SessionAnalyticsResponse(BaseModel):
    totalSessions: int
    activeSessions: int
    completedSessions: int
    errorSessions: int
    avgDurationMs: float
    avgTtfbMs: float | None = None
    p50TtfbMs: float | None = None
    p95TtfbMs: float | None = None
    avgTtfaMs: float | None = None
    p50TtfaMs: float | None = None
    p95TtfaMs: float | None = None
    totalLlmTokens: int = 0
    totalTtsChars: int = 0


# ---------- Organization Usage Quotas ----------


class OrgQuotaUpdateRequest(BaseModel):
    maxConcurrentSessions: int | None = Field(default=None, ge=0, le=100000)
    maxMonthlyMinutes: int | None = Field(default=None, ge=0, le=100_000_000)
    maxMonthlySessions: int | None = Field(default=None, ge=0, le=100_000_000)
    maxAgents: int | None = Field(default=None, ge=0, le=10000)


class OrgUsageSummary(BaseModel):
    month: str  # YYYY-MM (UTC)
    activeSessions: int = 0
    monthlyMinutes: float = 0.0
    monthlySessions: int = 0
    agentCount: int = 0


class OrgQuotaResponse(BaseModel):
    namespace: str
    projectName: str | None = None
    maxConcurrentSessions: int | None = None
    maxMonthlyMinutes: int | None = None
    maxMonthlySessions: int | None = None
    maxAgents: int | None = None
    usage: OrgUsageSummary
    updatedAt: datetime | None = None
