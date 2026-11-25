"""Core Kubernetes labels, CRD identifiers, and state enums."""

from enum import StrEnum

CRD_GROUP = "voiceplane.io"
CRD_VERSION = "v1alpha1"
CRD_PLURAL = "voiceagents"
CRD_KIND = "VoiceAgent"
CRD_API_VERSION = f"{CRD_GROUP}/{CRD_VERSION}"

LABEL_MANAGED_BY = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "voiceplane-operator"
LABEL_AGENT = "voiceplane.io/agent"
LABEL_REVISION = "voiceplane.io/revision"
LABEL_STATE = "voiceplane.io/state"
LABEL_SESSION_ID = "voiceplane.io/session-id"
LABEL_SECRET_TYPE = "voiceplane.io/secret-type"
# Marks namespaces the platform provisioned for tenants. The gateway only operates in (and the
# admission policy only lets it bind roles in) namespaces carrying this label (H2, M1).
LABEL_TENANT_NAMESPACE = "voiceplane.io/tenant"
AGENT_NETWORK_POLICY_NAME = "voiceplane-agents-isolation"


def code_configmap_name(agent_name: str) -> str:
    """Name of the managed ConfigMap holding an agent's bot.py (a valid 63-char DNS label)."""
    return f"voiceplane-code-{agent_name}"[:63].rstrip("-")


def canary_code_configmap_name(agent_name: str) -> str:
    """Name of the managed ConfigMap holding an agent's canary bot.py."""
    base = f"voiceplane-code-{agent_name}"[:56].rstrip("-")
    return f"{base}-canary"


ANNOTATION_SESSION_STARTED_AT = "voiceplane.io/session-started-at"
ANNOTATION_COOLDOWN_UNTIL = "voiceplane.io/cooldown-until"
ANNOTATION_DRAIN_STARTED_AT = "voiceplane.io/drain-started-at"
ANNOTATION_POD_PORT = "voiceplane.io/runner-port"

DEFAULT_RUNNER_PORT = 8080
DEFAULT_AGENTS_NAMESPACE = "voiceplane-agents"
DEFAULT_SYSTEM_NAMESPACE = "voiceplane-system"

# RBAC role hierarchy shared by the gateway's authorization checks and the key-owner scope check.
ROLE_LEVEL: dict[str, int] = {"viewer": 1, "operator": 2, "admin": 3, "system_admin": 4}

# Namespaces reserved for Kubernetes / Voiceplane control plane; agent workloads and
# tenant secrets must never be deployed into or mutated within these namespaces.
RESERVED_SYSTEM_NAMESPACES: frozenset[str] = frozenset(
    {
        "kube-system",
        "kube-public",
        "kube-node-lease",
        DEFAULT_SYSTEM_NAMESPACE,
    }
)


class PodState(StrEnum):
    """Finite state machine states for a single Voiceplane agent pod."""

    PENDING = "pending"
    WARM = "warm"
    ACTIVE = "active"
    DRAINING = "draining"
    TERMINATED = "terminated"


class ReusePolicy(StrEnum):
    """Controls whether a pod is recycled or returned to warm pool after a session."""

    NEVER = "Never"
    COOLDOWN = "Cooldown"


class TransportType(StrEnum):
    """Supported real-time media transports."""

    LIVEKIT = "livekit"
    DAILY = "daily"
    WEBSOCKET = "websocket"
    SMALLWEBRTC = "smallwebrtc"
    SIP = "sip"
    MOQ = "moq"


TELEPHONY_PROVIDERS: tuple[str, ...] = (
    "twilio",
    "telnyx",
    "plivo",
    "exotel",
    "vonage",
    "jambonz",
    "genesys",
)
