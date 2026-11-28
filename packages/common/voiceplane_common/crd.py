"""Pydantic v2 models representing the VoiceAgent Kubernetes CRD."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from voiceplane_common.constants import TELEPHONY_PROVIDERS, ReusePolicy, TransportType
from voiceplane_common.transfer import normalize_transfer_target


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
    telephonyProviders: list[str] = Field(default_factory=lambda: list(TELEPHONY_PROVIDERS))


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
    # Call-transfer targets a browser/client holding only the per-session ``sessionToken`` may
    # reach (S1). Empty (the default) means session-token callers cannot transfer at all; API
    # keys and dashboard users are unaffected. Entries are exact targets (``sip:2000@pbx.local``)
    # or prefixes ending in ``*`` (``+1800*``); no other wildcards.
    transferAllowlist: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("default", mode="before")
    @classmethod
    def _normalize_default_transport(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() in ("webrtc", "whip"):
            return TransportType.SMALLWEBRTC
        return value

    @field_validator("transferAllowlist")
    @classmethod
    def _validate_transfer_allowlist(cls, value: list[str]) -> list[str]:
        entries: list[str] = []
        for raw in value:
            entry = raw.strip()
            if not entry or entry in entries:
                continue
            if len(entry) > 256 or any(ch.isspace() for ch in entry):
                raise ValueError(f"transferAllowlist entry {entry!r} is invalid")
            if entry.endswith("*"):
                if entry == "*":
                    raise ValueError("transferAllowlist cannot contain a bare '*'")
            else:
                normalize_transfer_target(entry)  # exact entries must be dialable targets
            entries.append(entry)
        return entries


class ObservabilitySpec(BaseModel):
    enableOtel: bool = True
    otlpEndpoint: str | None = None
    # Call Session Viewer content capture is opt-in (C1): without these, user/bot transcript text
    # and tool-call arguments/results are redacted before the gateway stores them.
    captureTranscripts: bool = False
    captureToolPayloads: bool = False
    # Opt-in automatic call audio recording (Tier 1: runner WAV capture + optional LiveKit Egress).
    autoRecord: bool = False


class CanarySpec(BaseModel):
    """Canary traffic-splitting configuration for gradual agent rollouts."""

    revision: str = Field(
        ...,
        min_length=1,
        max_length=32,
        pattern=r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$",
    )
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


class VoiceAgentSpec(BaseModel):
    """Desired state of a VoiceAgent CRD."""

    image: str = Field(..., min_length=1, description="Container image for the Pipecat bot")
    # Unset lets the operator choose: Always while forceImagePullAlways is on (the default),
    # IfNotPresent when it is off (kind, where images are loaded rather than pulled).
    imagePullPolicy: Literal["Always", "IfNotPresent", "Never"] | None = None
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
    secretDigests: dict[str, str] = Field(
        default_factory=dict,
        description="SHA-256 digests of Secrets so secret updates trigger zero-downtime rollouts",
    )
    rolloutNonce: str | None = Field(
        default=None,
        description="Optional explicit restart nonce to trigger a zero-downtime warm-pool rollout",
    )
    canary: CanarySpec | None = Field(
        default=None,
        description="Optional canary release configuration for weighted traffic splitting",
    )


# Canary fields that replace the stable value when set (not None; an empty list still overrides).
_CANARY_OVERRIDE_IF_SET = (
    "imagePullSecrets",
    "command",
    "args",
    "runnerPort",
    "resources",
    "secretRefs",
    "env",
)
# Canary fields that fall back to the stable value when None or empty.
_CANARY_OVERRIDE_IF_TRUTHY = ("imagePullPolicy", "agentProfile")


def build_canary_pod_spec(spec: VoiceAgentSpec) -> VoiceAgentSpec:
    """Materialize a standalone VoiceAgentSpec for spawning canary pods."""
    c = spec.canary
    if c is None:
        return spec
    update: dict[str, Any] = {
        f: list(v) if isinstance(v, list) else v
        for f in _CANARY_OVERRIDE_IF_SET
        if (v := getattr(c, f)) is not None
    }
    update.update({f: v for f in _CANARY_OVERRIDE_IF_TRUTHY if (v := getattr(c, f))})
    # The canary never inherits the stable bot code: no canary code means no mounted bot.py.
    update.update(
        image=c.image, codeConfigMap=c.codeConfigMap, codeSha256=c.codeSha256, canary=None
    )
    return spec.model_copy(update=update)


class PoolCounts(BaseModel):
    pending: int = 0
    warm: int = 0
    active: int = 0
    draining: int = 0
    total: int = 0


_DEFAULT_DRAIN_GRACE_SECONDS = SessionSpec.model_fields["drainGracePeriodSeconds"].default


def compute_revision(spec: VoiceAgentSpec) -> str:
    """Compute a deterministic 10-char pod-template revision hash.

    Only fields that require cycling pods (image, env, secrets, resources, command/args,
    transports, reuse policy, drain grace, node placement, observability) are included so
    scaling min/maxAgents does NOT trigger a rolling replacement of warm/active pods.

    Fields added to the fingerprint later (``transports``, ``scaling.reusePolicy``,
    ``session.drainGracePeriodSeconds``) only enter it when they differ from their defaults,
    so agents that never set them keep their revision and are not rolled on upgrade.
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
        # "enableMetrics" was a dead field (removed); it stays in the fingerprint with its old
        # default so existing agents keep their revision and are not rolled on upgrade.
        "observability": {
            "enableMetrics": True,
            **spec.observability.model_dump(exclude={"autoRecord"}),
            **({"autoRecord": True} if spec.observability.autoRecord else {}),
        },
        "session_idle": spec.session.idleTimeoutSeconds,
    }
    if spec.codeConfigMap:
        template_fingerprint["codeConfigMap"] = spec.codeConfigMap
    if spec.codeSha256:
        template_fingerprint["codeSha256"] = spec.codeSha256
    if spec.secretDigests:
        template_fingerprint["secretDigests"] = sorted(spec.secretDigests.items())
    if spec.rolloutNonce:
        template_fingerprint["rolloutNonce"] = spec.rolloutNonce
    # The pod mounts the transport secretRefs and gets the reuse policy and drain grace as env,
    # so changing them must roll pods (POD-9). Values equal to the defaults are left out.
    transports = spec.transports.model_dump(mode="json", exclude_defaults=True)
    if transports:
        template_fingerprint["transports"] = transports
    if spec.scaling.reusePolicy != ReusePolicy.NEVER:
        template_fingerprint["reusePolicy"] = spec.scaling.reusePolicy.value
    if spec.session.drainGracePeriodSeconds != _DEFAULT_DRAIN_GRACE_SECONDS:
        template_fingerprint["drainGracePeriodSeconds"] = spec.session.drainGracePeriodSeconds
    raw = json.dumps(template_fingerprint, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:10]


def compute_canary_revision(spec: VoiceAgentSpec) -> str | None:
    """Compute the effective pod-template revision for the canary track.

    Combines ``spec.canary.revision`` with ``compute_revision(build_canary_pod_spec(spec))``
    so rotating a shared Secret (``secretDigests``), bumping ``rolloutNonce``, or changing any
    inherited stable setting rolls canary pods alongside stable pods. When ``spec.canary.revision``
    already matches the materialized canary pod hash, it is returned verbatim.
    """
    c = spec.canary
    if c is None or c.weight <= 0:
        return None
    stable_rev = compute_revision(spec)
    if c.revision == stable_rev:
        return None
    pod_rev = compute_revision(build_canary_pod_spec(spec))
    if c.revision == pod_rev:
        return pod_rev
    raw = f"{c.revision}:{pod_rev}".encode()
    derived = hashlib.sha256(raw).hexdigest()[:10]
    if derived == stable_rev:
        derived = hashlib.sha256(b"canary:" + raw).hexdigest()[:10]
    return derived
