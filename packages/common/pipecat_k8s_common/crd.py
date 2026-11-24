"""Pydantic v2 models representing the PipecatAgent Kubernetes CRD."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from pipecat_k8s_common.constants import (
    CRD_API_VERSION,
    CRD_KIND,
    TELEPHONY_PROVIDERS,
    ReusePolicy,
    TransportType,
)


class EnvVarSpec(BaseModel):
    name: str
    value: str = ""


class ScalingSpec(BaseModel):
    """Warm pool and autoscaling controls."""

    minAgents: int = Field(
        default=0, ge=0, le=100, description="Minimum idle warm pods to maintain"
    )
    maxAgents: int = Field(
        default=10, ge=1, le=500, description="Hard concurrency cap (returns 429)"
    )
    cooldownSeconds: int = Field(
        default=300,
        ge=0,
        le=3600,
        description="Warm retention window after session completion when reusePolicy=Cooldown",
    )
    reusePolicy: ReusePolicy = Field(
        default=ReusePolicy.NEVER,
        description="Never (fresh pod per call) or Cooldown (return pod to warm pool)",
    )
    coldStartTimeoutSeconds: int = Field(
        default=60,
        ge=5,
        le=600,
        description="Max wait time for a cold-start pod when no warm pods are available",
    )

    @model_validator(mode="after")
    def validate_bounds(self) -> ScalingSpec:
        if self.minAgents > self.maxAgents:
            raise ValueError("minAgents cannot exceed maxAgents")
        return self


class SessionSpec(BaseModel):
    """Session timeout and zero-downtime draining settings."""

    maxDurationSeconds: int = Field(
        default=3600,
        ge=30,
        le=14400,
        description="Hard upper bound for a single call before watchdog termination",
    )
    idleTimeoutSeconds: int = Field(
        default=300,
        ge=10,
        le=3600,
        description="Pipeline inactivity timeout passed to the runner",
    )
    drainGracePeriodSeconds: int = Field(
        default=3600,
        ge=10,
        le=14400,
        description="Max grace period to let draining pods finish live calls on rolling update",
    )


class LiveKitTransportSpec(BaseModel):
    enabled: bool = True
    url: str | None = None
    internalUrl: str | None = None
    secretRef: str | None = None


class DailyTransportSpec(BaseModel):
    enabled: bool = False
    apiUrl: str | None = None
    secretRef: str | None = None


class WebSocketTransportSpec(BaseModel):
    enabled: bool = True
    telephonyProviders: list[str] = Field(
        default_factory=lambda: list(TELEPHONY_PROVIDERS)
    )


class SmallWebRTCTransportSpec(BaseModel):
    enabled: bool = True
    iceServers: list[dict[str, Any]] = Field(default_factory=list)
    internalIceServers: list[dict[str, Any]] = Field(default_factory=list)
    secretRef: str | None = None
    iceCredentialsUrl: str | None = None
    # auto | static | metered | cloudflare | xirsys | twilio | custom_url
    iceProvider: str | None = None


class SipTransportSpec(BaseModel):
    enabled: bool = True
    domain: str | None = None
    user: str | None = None
    transport: str = "udp"  # udp | tcp | tls
    secretRef: str | None = None
    # Per-session sipDomain/sipPassword/sipDialoutUri from public callers are ignored unless
    # the agent owner opts in (L7): otherwise a caller could redirect SIP dial-out.
    allowSessionOverrides: bool = False


class MoqTransportSpec(BaseModel):
    enabled: bool = True
    relayUrl: str | None = None
    internalRelayUrl: str | None = None
    verifySsl: bool = True
    # Per-session moqRelayUrl/moqVerifySsl from public callers are ignored unless enabled (L7).
    allowSessionOverrides: bool = False


class TransportsSpec(BaseModel):
    default: TransportType = TransportType.LIVEKIT
    livekit: LiveKitTransportSpec = Field(default_factory=LiveKitTransportSpec)
    daily: DailyTransportSpec = Field(default_factory=DailyTransportSpec)
    websocket: WebSocketTransportSpec = Field(default_factory=WebSocketTransportSpec)
    smallwebrtc: SmallWebRTCTransportSpec = Field(default_factory=SmallWebRTCTransportSpec)
    sip: SipTransportSpec = Field(default_factory=SipTransportSpec)
    moq: MoqTransportSpec = Field(default_factory=MoqTransportSpec)

    @field_validator("default", mode="before")
    @classmethod
    def _normalize_default_transport(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() in ("webrtc", "whip"):
            return TransportType.SMALLWEBRTC
        return value


class ObservabilitySpec(BaseModel):
    enableOtel: bool = True
    otlpEndpoint: str | None = None
    enableMetrics: bool = True
    # Call Session Viewer content capture is opt-in (C1): without these, user/bot transcript text
    # and tool-call arguments/results are redacted before the gateway stores them.
    captureTranscripts: bool = False
    captureToolPayloads: bool = False


class CanarySpec(BaseModel):
    """Canary traffic-splitting configuration for gradual agent rollouts."""

    revision: str = Field(..., min_length=1, max_length=32)
    weight: int = Field(
        default=0,
        ge=0,
        le=100,
        description="Percentage of new sessions routed to the canary revision (0-100)",
    )
    image: str = Field(..., min_length=1)
    imagePullPolicy: Literal["Always", "IfNotPresent", "Never"] | None = None
    imagePullSecrets: list[str] | None = None
    command: list[str] | None = None
    args: list[str] | None = None
    runnerPort: int | None = Field(default=None, ge=1, le=65535)
    agentProfile: str | None = None
    resources: dict[str, Any] | None = None
    secretRefs: list[str] | None = None
    env: list[EnvVarSpec] | None = None
    codeConfigMap: str | None = None
    codeSha256: str | None = None
    note: str = ""


class PipecatAgentSpec(BaseModel):
    """Desired state of a PipecatAgent CRD."""

    image: str = Field(..., min_length=1, description="Container image for the Pipecat bot")
    imagePullPolicy: Literal["Always", "IfNotPresent", "Never"] = Field(default="Always")
    imagePullSecrets: list[str] = Field(default_factory=list)
    command: list[str] | None = None
    args: list[str] | None = None
    runnerPort: int = Field(default=8080, ge=1, le=65535)
    agentProfile: str = Field(default="agent-1x")
    resources: dict[str, Any] | None = None
    scaling: ScalingSpec = Field(default_factory=ScalingSpec)
    session: SessionSpec = Field(default_factory=SessionSpec)
    transports: TransportsSpec = Field(default_factory=TransportsSpec)
    secretRefs: list[str] = Field(
        default_factory=list,
        description="Cluster-local Kubernetes Secret names injected via envFrom",
    )
    env: list[EnvVarSpec] = Field(default_factory=list)
    nodeSelector: dict[str, str] = Field(default_factory=dict)
    tolerations: list[dict[str, Any]] = Field(default_factory=list)
    serviceAccountName: str | None = None
    codeConfigMap: str | None = Field(
        default=None,
        description="Optional managed ConfigMap containing bot.py mounted read-only at /app/bot.py",
    )
    codeSha256: str | None = Field(
        default=None,
        description="SHA-256 digest of mounted bot.py for zero-downtime rolling updates",
    )
    observability: ObservabilitySpec = Field(default_factory=ObservabilitySpec)
    canary: CanarySpec | None = Field(
        default=None,
        description="Optional canary release configuration for weighted traffic splitting",
    )


def build_canary_pod_spec(spec: PipecatAgentSpec) -> PipecatAgentSpec:
    """Materialize a standalone PipecatAgentSpec for spawning canary pods."""
    if spec.canary is None:
        return spec
    c = spec.canary
    return spec.model_copy(
        update={
            "image": c.image,
            "imagePullPolicy": c.imagePullPolicy or spec.imagePullPolicy,
            "imagePullSecrets": (
                list(c.imagePullSecrets)
                if c.imagePullSecrets is not None
                else spec.imagePullSecrets
            ),
            "command": c.command if c.command is not None else spec.command,
            "args": c.args if c.args is not None else spec.args,
            "runnerPort": c.runnerPort if c.runnerPort is not None else spec.runnerPort,
            "agentProfile": c.agentProfile or spec.agentProfile,
            "resources": c.resources if c.resources is not None else spec.resources,
            "secretRefs": list(c.secretRefs) if c.secretRefs is not None else spec.secretRefs,
            "env": list(c.env) if c.env is not None else spec.env,
            "codeConfigMap": c.codeConfigMap,
            "codeSha256": c.codeSha256,
            "canary": None,
        }
    )


class PoolCounts(BaseModel):
    pending: int = 0
    warm: int = 0
    active: int = 0
    draining: int = 0
    total: int = 0


class PipecatAgentStatus(BaseModel):
    observedGeneration: int = 0
    currentRevision: str = ""
    canaryRevision: str | None = None
    phase: str = "Pending"
    counts: PoolCounts = Field(default_factory=PoolCounts)
    message: str = ""


class PipecatAgent(BaseModel):
    apiVersion: str = CRD_API_VERSION
    kind: str = CRD_KIND
    metadata: dict[str, Any]
    spec: PipecatAgentSpec
    status: PipecatAgentStatus = Field(default_factory=PipecatAgentStatus)


def compute_revision(spec: PipecatAgentSpec) -> str:
    """Compute a deterministic 10-char pod-template revision hash.

    Only fields that require cycling pods (image, env, secrets, resources, command/args,
    transports, node placement, observability) are included so scaling min/maxAgents
    does NOT trigger a rolling replacement of warm/active pods.
    """
    template_fingerprint = {
        "image": spec.image,
        "imagePullPolicy": spec.imagePullPolicy,
        "imagePullSecrets": sorted(spec.imagePullSecrets),
        "command": spec.command,
        "args": spec.args,
        "runnerPort": spec.runnerPort,
        "agentProfile": spec.agentProfile,
        "resources": spec.resources,
        "secretRefs": sorted(spec.secretRefs),
        "env": sorted((e.name, e.value) for e in spec.env),
        "nodeSelector": sorted(spec.nodeSelector.items()),
        "tolerations": spec.tolerations,
        "serviceAccountName": spec.serviceAccountName,
        "observability": spec.observability.model_dump(),
        "session_idle": spec.session.idleTimeoutSeconds,
    }
    if spec.codeConfigMap:
        template_fingerprint["codeConfigMap"] = spec.codeConfigMap
    if spec.codeSha256:
        template_fingerprint["codeSha256"] = spec.codeSha256
    raw = json.dumps(template_fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:10]
