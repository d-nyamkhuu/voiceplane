"""State shared by the per-transport ``prepare`` steps of a session start.

``routes/public.py`` claims a pod, builds a :class:`SessionStart`, and calls the chosen
transport module's ``prepare(start)``. Each ``prepare`` fills the transport's fields on
``start.activate`` (sent to the pod) and ``start.response`` (returned to the client), raising
``HTTPException`` to refuse. Whatever it reserves before it can fail is recorded on ``start``
(e.g. ``locked_livekit_room``) so the caller can roll it back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from voiceplane_common.crd import VoiceAgentSpec
from voiceplane_common.models import (
    ActivatePodRequest,
    StartSessionRequest,
    StartSessionResponse,
)

if TYPE_CHECKING:  # context imports the transport provisioners
    from voiceplane_gateway.context import GatewayContext


@dataclass
class SessionStart:
    ctx: GatewayContext
    agent_name: str
    namespace: str
    spec: VoiceAgentSpec
    session_id: str
    req: StartSessionRequest
    activate: ActivatePodRequest
    response: StartSessionResponse
    telephony_provider: str | None = None
    call_data: dict[str, Any] | None = None
    # Set as soon as the LiveKit room lock is held, so a later failure can release it.
    locked_livekit_room: str | None = None
    daily_room_name: str | None = None
    trusted_dialout_uri: str | None = None


async def collect_agent_secret_config(
    ctx: GatewayContext,
    spec: VoiceAgentSpec,
    namespace: str,
    explicit_secret_ref: str | None = None,
) -> dict[str, str]:
    """Merge agent env vars and referenced Opaque secrets server-side (never exposed to clients)."""
    merged: dict[str, str] = {e.name: e.value for e in (spec.env or []) if e.name}
    if ctx.k8s.connected:
        secret_names: list[str] = list(spec.secretRefs or [])
        if explicit_secret_ref and explicit_secret_ref not in secret_names:
            secret_names.append(explicit_secret_ref)
        elif explicit_secret_ref and explicit_secret_ref in secret_names:
            # Ensure explicit transport secretRef takes highest precedence
            secret_names = [s for s in secret_names if s != explicit_secret_ref] + [
                explicit_secret_ref
            ]
        for sec_name in secret_names:
            data = await ctx.k8s.get_secret_data(
                sec_name, namespace=namespace, allow_external=True
            )
            if isinstance(data, dict):
                merged.update({str(k): str(v) for k, v in data.items() if v is not None})
    return merged


async def collect_transport_config(
    start: SessionStart, explicit_secret_ref: str | None = None
) -> dict[str, str]:
    """Merge agent env vars and referenced Opaque secrets server-side (never exposed to clients)."""
    return await collect_agent_secret_config(
        start.ctx, start.spec, start.namespace, explicit_secret_ref=explicit_secret_ref
    )
