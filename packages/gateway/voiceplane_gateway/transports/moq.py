"""Media over QUIC (MoQ relay) session-start step."""

from __future__ import annotations

from fastapi import HTTPException

from voiceplane_gateway.ssrf import (
    SSRFBlockedError,
    _UnresolvableHostError,
    validate_outbound_url,
)
from voiceplane_gateway.transports.session import SessionStart


async def prepare(start: SessionStart) -> None:
    """Resolve the relay URLs and MoQ namespace the bot and the client meet on."""
    req, moq_spec, settings = start.req, start.spec.transports.moq, start.ctx.settings
    moq_overrides = moq_spec.allowSessionOverrides
    if not moq_overrides and (req.moqRelayUrl or req.moqVerifySsl is not None):
        raise HTTPException(
            status_code=403,
            detail=(
                "Per-session moqRelayUrl/moqVerifySsl overrides are disabled for "
                f"'{start.agent_name}' (spec.transports.moq.allowSessionOverrides)"
            ),
        )
    if moq_overrides and req.moqRelayUrl:
        try:
            await validate_outbound_url(
                req.moqRelayUrl,
                allow_internal_hosts=settings.parsed_allowed_internal_hosts(),
            )
        except _UnresolvableHostError:
            # Static host/scheme/IP policy already passed; offline DNS in airgapped setups is ok.
            pass
        except SSRFBlockedError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid moqRelayUrl: {exc}"
            ) from exc
    client_relay = req.moqRelayUrl or moq_spec.relayUrl or settings.moq_relay_url
    internal_relay = (
        req.moqRelayUrl
        or moq_spec.internalRelayUrl
        or settings.moq_internal_relay_url
        or client_relay
    )
    if not internal_relay:
        raise HTTPException(
            status_code=400,
            detail=(
                "MOQ transport requires moqRelayUrl in request, agent spec.transports.moq, "
                "or VOICEPLANE_MOQ_RELAY_URL"
            ),
        )
    default_ns = f"{start.namespace}-{start.agent_name}-{start.session_id[:12]}"
    moq_ns = (req.moqNamespace or default_ns).strip()
    verify_ssl = (
        req.moqVerifySsl
        if req.moqVerifySsl is not None
        else (moq_spec.verifySsl and settings.moq_verify_ssl)
    )
    activate = start.activate
    activate.moqRelayUrl = internal_relay
    activate.moqNamespace = moq_ns
    activate.moqParticipantId = "bot"
    activate.moqPeerId = "user"
    activate.moqVerifySsl = verify_ssl
    start.response.moqRelayUrl = client_relay or internal_relay
    start.response.moqNamespace = moq_ns
    start.response.moqParticipantId = "user"
    start.response.moqPeerId = "bot"
