"""Shared schemas, CRD specs, auth, and state primitives for pipecat-kubernetes."""

from pipecat_k8s_common.constants import (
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
from pipecat_k8s_common.crd import (
    PipecatAgent,
    PipecatAgentSpec,
    PipecatAgentStatus,
    PoolCounts,
    ScalingSpec,
    SessionSpec,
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
    "PipecatAgent",
    "PipecatAgentSpec",
    "PipecatAgentStatus",
    "PoolCounts",
    "ScalingSpec",
    "SessionSpec",
    "compute_revision",
]
