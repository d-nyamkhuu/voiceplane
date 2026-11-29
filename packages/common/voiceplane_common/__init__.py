"""Shared schemas, CRD specs, auth, and state primitives for voiceplane."""

from voiceplane_common.constants import (
    CRD_GROUP,
    CRD_KIND,
    CRD_PLURAL,
    CRD_VERSION,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_SESSION_ID,
    LABEL_STATE,
    PodState,
    ReusePolicy,
    TransportType,
)
from voiceplane_common.crd import (
    PoolCounts,
    ScalingSpec,
    SessionSpec,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)

__all__ = [
    "CRD_GROUP",
    "CRD_KIND",
    "CRD_PLURAL",
    "CRD_VERSION",
    "LABEL_AGENT",
    "LABEL_MANAGED_BY",
    "LABEL_REVISION",
    "LABEL_SESSION_ID",
    "LABEL_STATE",
    "PodState",
    "ReusePolicy",
    "TransportType",
    "VoiceAgentSpec",
    "PoolCounts",
    "ScalingSpec",
    "SessionSpec",
    "compute_canary_revision",
    "compute_revision",
]
