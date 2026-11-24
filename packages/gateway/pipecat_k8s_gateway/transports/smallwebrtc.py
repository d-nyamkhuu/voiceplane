"""SmallWebRTC ICE/TURN server configuration helpers."""

from __future__ import annotations

from typing import Any

from pipecat_k8s_common.crd import PipecatAgentSpec


def resolve_ice_servers(
    spec: PipecatAgentSpec, default_ice_servers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if spec.transports.smallwebrtc.iceServers:
        return spec.transports.smallwebrtc.iceServers
    return default_ice_servers
