"""Pydantic v2 models representing the PipecatAgent Kubernetes CRD."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field, model_validator

from pipecat_k8s_common.constants import CRD_API_VERSION, CRD_KIND, ReusePolicy, TransportType


class EnvVarSpec(BaseModel):
    name: str
    value: str = ""


class ScalingSpec(BaseModel):
    """Warm pool and autoscaling controls."""

    minAgents: int = Field(default=0, ge=0, description="Minimum idle warm pods to maintain")
    maxAgents: int = Field(default=10, ge=1, description="Hard concurrency cap (returns 429)")
    cooldownSeconds: int = Field(
        default=300,
        ge=0,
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
        description="Hard upper bound for a single call before watchdog termination",
    )
    idleTimeoutSeconds: int = Field(
        default=300,
        ge=10,
        description="Pipeline inactivity timeout passed to the runner",
    )
    drainGracePeriodSeconds: int = Field(
        default=3600,
        ge=10,
        description="Max grace period to let draining pods finish live calls on rolling update",
    )


class LiveKitTransportSpec(BaseModel):
    enabled: bool = True
    url: str | None = None
    secretRef: str | None = None


class DailyTransportSpec(BaseModel):
    enabled: bool = False
    secretRef: str | None = None


class WebSocketTransportSpec(BaseModel):
    enabled: bool = True
    telephonyProviders: list[str] = Field(
        default_factory=lambda: ["twilio", "telnyx", "plivo", "exotel"]
    )


class SmallWebRTCTransportSpec(BaseModel):
    enabled: bool = True
    iceServers: list[dict[str, Any]] = Field(default_factory=list)


class TransportsSpec(BaseModel):
    default: TransportType = TransportType.LIVEKIT
    livekit: LiveKitTransportSpec = Field(default_factory=LiveKitTransportSpec)
    daily: DailyTransportSpec = Field(default_factory=DailyTransportSpec)
    websocket: WebSocketTransportSpec = Field(default_factory=WebSocketTransportSpec)
    smallwebrtc: SmallWebRTCTransportSpec = Field(default_factory=SmallWebRTCTransportSpec)


class ObservabilitySpec(BaseModel):
    enableOtel: bool = True
    otlpEndpoint: str | None = None
    enableMetrics: bool = True


class PipecatAgentSpec(BaseModel):
    """Desired state of a PipecatAgent CRD."""

    image: str = Field(..., min_length=1, description="Container image for the Pipecat bot")
    imagePullPolicy: str = Field(default="IfNotPresent")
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
    observability: ObservabilitySpec = Field(default_factory=ObservabilitySpec)


class PoolCounts(BaseModel):
    pending: int = 0
    warm: int = 0
    active: int = 0
    draining: int = 0
    total: int = 0


class PipecatAgentStatus(BaseModel):
    observedGeneration: int = 0
    currentRevision: str = ""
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
    raw = json.dumps(template_fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:10]
