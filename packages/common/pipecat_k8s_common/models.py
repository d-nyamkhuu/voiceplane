"""Public (Pipecat Cloud-compatible) and Private Control Plane API schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from pipecat_k8s_common.constants import TransportType
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts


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


class SessionCompletionRequest(BaseModel):
    """Internal Runner -> Gateway completion callback."""

    podName: str
    status: str = "completed"  # completed | error | timeout | cancelled
    exitReason: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)


class AgentUpsertRequest(BaseModel):
    name: str = Field(..., pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63)
    namespace: str | None = None
    spec: PipecatAgentSpec
    botCode: str | None = Field(
        default=None,
        description="Optional Python bot.py source code mounted via managed ConfigMap (<= 256 KiB)",
    )
    clearBotCode: bool = Field(
        default=False,
        description="Set true when switching an agent from inline bot.py back to a custom image",
    )


class AgentCodeResponse(BaseModel):
    agentName: str
    namespace: str
    configMap: str
    code: str
    sha256: str


class AgentScaleRequest(BaseModel):
    minAgents: int = Field(..., ge=0)
    maxAgents: int = Field(..., ge=1)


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


class AgentResponse(BaseModel):
    name: str
    namespace: str
    revision: str
    phase: str
    spec: PipecatAgentSpec
    counts: PoolCounts
    createdAt: str | None = None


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
    name: str = Field(..., pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63)
    data: dict[str, str] = Field(default_factory=dict)


class ImagePullSecretRequest(BaseModel):
    name: str = Field(..., pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63)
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
    defaultRunnerImage: str = "pipecat-k8s/runner-base:dev"


# ---------- Auth, Users (RBAC), API Keys & AI Providers ----------


class UserResponse(BaseModel):
    id: str
    email: str
    name: str
    role: str  # system_admin | admin | operator | viewer
    authProvider: str  # local | oauth2
    allowedNamespaces: list[str] = Field(default_factory=lambda: ["*"])
    isActive: bool
    createdAt: datetime
    lastLoginAt: datetime | None = None


class UserCreateRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    name: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=6, max_length=128)
    role: str = Field(default="operator", pattern=r"^(system_admin|admin|operator|viewer)$")
    allowedNamespaces: list[str] | None = None


class UserUpdateRequest(BaseModel):
    name: str | None = None
    role: str | None = Field(default=None, pattern=r"^(system_admin|admin|operator|viewer)$")
    allowedNamespaces: list[str] | None = None
    isActive: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)


class LocalLoginRequest(BaseModel):
    email: str
    password: str


class AuthConfigResponse(BaseModel):
    authMode: str  # optional | enforced
    authRequired: bool
    localLoginEnabled: bool
    oauth2Enabled: bool
    oauth2ProviderName: str | None = None
    oauth2LoginUrl: str | None = None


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
    secretSetName: str = Field(
        default="ai-provider-secrets",
        pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$",
        max_length=63,
    )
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
    newPassword: str = Field(..., min_length=6, max_length=128)


class SipTrunkCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    numbers: list[str] = Field(default_factory=list)
    allowedAddresses: list[str] = Field(default_factory=list)
    authUsername: str | None = None
    authPassword: str | None = None


class SipDispatchRuleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    roomPrefix: str = Field(default="sip-")
    trunkIds: list[str] = Field(default_factory=list)
    agentName: str | None = None
    pin: str | None = None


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
    name: str = Field(..., pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63)
    namespace: str = Field(..., pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", max_length=63)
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
    createdAt: datetime


class SessionAnalyticsResponse(BaseModel):
    totalSessions: int
    activeSessions: int
    completedSessions: int
    errorSessions: int
    avgDurationMs: float
    avgTtfbMs: float | None = None
    avgTtfaMs: float | None = None
    totalLlmTokens: int = 0
    totalTtsChars: int = 0
