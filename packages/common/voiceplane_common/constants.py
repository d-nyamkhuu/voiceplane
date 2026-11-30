"""Core Kubernetes labels, CRD identifiers, and state enums."""

import hashlib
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
# admission policy only lets it bind roles in) namespaces carrying this label.
LABEL_TENANT_NAMESPACE = "voiceplane.io/tenant"
AGENT_NETWORK_POLICY_NAME = "voiceplane-agents-isolation"
AGENT_ACTIVE_PDB_NAME = "voiceplane-active-calls-pdb"


def code_configmap_name(agent_name: str) -> str:
    """Managed ConfigMap name for an agent's bot.py (collision-safe 63-char DNS label)."""
    full = f"voiceplane-code-{agent_name}"
    if len(full) <= 63:
        return full.rstrip("-")
    digest = hashlib.sha256(agent_name.encode("utf-8")).hexdigest()[:8]
    prefix = f"voiceplane-code-{agent_name}"[:54].rstrip("-")
    return f"{prefix}-{digest}"


# "voiceplane-code-" plus a hyphen: an agent name (a DNS name) never starts with "-", so no
# code_configmap_name() result can begin with this prefix.
_CANARY_CODE_PREFIX = "voiceplane-code--"


def canary_code_configmap_name(agent_name: str) -> str:
    """Managed ConfigMap name for an agent's canary bot.py (collision-safe 63-char DNS label).

    ``voiceplane-code--<agent>-canary``: the double hyphen means the canary of ``foo`` can
    never be the stable ConfigMap of an agent called ``foo-canary``. Agents deployed
    before this change may still reference :func:`legacy_canary_code_configmap_name`.
    """
    full = f"{_CANARY_CODE_PREFIX}{agent_name}".rstrip("-")
    if len(full) + len("-canary") <= 63:
        return f"{full}-canary"
    digest = hashlib.sha256(agent_name.encode("utf-8")).hexdigest()[:8]
    return f"{full[:46].rstrip('-')}-{digest}-canary"


def legacy_canary_code_configmap_name(agent_name: str) -> str:
    """The canary ConfigMap name used before the rename (``voiceplane-code-<agent>-canary``).

    It can equal ``code_configmap_name(f"{agent_name}-canary")``, i.e. another agent's stable
    code. Only read it for canaries that already reference it, and only delete it after
    checking the ConfigMap's ``voiceplane.io/agent`` label names this agent.
    """
    if len(agent_name) <= 40:
        base = f"voiceplane-code-{agent_name}".rstrip("-")
        return f"{base}-canary"
    digest = hashlib.sha256(agent_name.encode("utf-8")).hexdigest()[:8]
    prefix = f"voiceplane-code-{agent_name}"[:47].rstrip("-")
    return f"{prefix}-{digest}-canary"


ANNOTATION_SESSION_STARTED_AT = "voiceplane.io/session-started-at"
ANNOTATION_COOLDOWN_UNTIL = "voiceplane.io/cooldown-until"
ANNOTATION_DRAIN_STARTED_AT = "voiceplane.io/drain-started-at"
ANNOTATION_POD_PORT = "voiceplane.io/runner-port"

DEFAULT_RUNNER_PORT = 8080
DEFAULT_AGENTS_NAMESPACE = "voiceplane-agents"
DEFAULT_SYSTEM_NAMESPACE = "voiceplane-system"

# RBAC role hierarchy shared by the gateway's authorization checks and the key-owner scope check.
ROLE_LEVEL: dict[str, int] = {"viewer": 1, "operator": 2, "admin": 3, "system_admin": 4}

# How long after a session's claim the runner's own maxDuration timeout can still be running:
# its timer starts at activation, which for WebSocket/WebRTC follows the client connect (up to
# VOICEPLANE_CONNECT_TIMEOUT_SECONDS, 45 s), and its timeout then flushes the timeline, uploads
# the recording and calls back (about 100 s at most). The backstops wait past this window, in
# order: the gateway's session reaper (records `timeout`, stops the runner), then the
# operator's pod watchdog (deletes the pod) for a runner that hangs.
RUNNER_MAX_DURATION_WINDOW_SECONDS = 45 + 100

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
