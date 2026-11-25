"""Direct SIP (Pipecat SIPTransport) session-start step."""

from __future__ import annotations

from fastapi import HTTPException

from voiceplane_gateway.transports.session import SessionStart


async def prepare(start: SessionStart) -> None:
    """Resolve the SIP account the bot registers with (request > agent spec > platform)."""
    req, sip_spec, settings = start.req, start.spec.transports.sip, start.ctx.settings
    sip_overrides = sip_spec.allowSessionOverrides
    if not sip_overrides and (req.sipDomain or req.sipPassword or req.sipDialoutUri):
        raise HTTPException(
            status_code=403,
            detail=(
                "Per-session sipDomain/sipPassword/sipDialoutUri overrides are disabled "
                f"for '{start.agent_name}' (spec.transports.sip.allowSessionOverrides)"
            ),
        )
    sip_domain = (
        (req.sipDomain if sip_overrides else None)
        or sip_spec.domain
        or settings.sip_default_domain
    )
    if not sip_domain:
        raise HTTPException(
            status_code=400,
            detail=(
                "SIP transport requires sipDomain in request, agent spec.transports.sip, "
                "or VOICEPLANE_SIP_DEFAULT_DOMAIN"
            ),
        )
    sip_user = (
        req.sipUser
        or sip_spec.user
        or settings.sip_default_user
        or f"voiceplane-{start.session_id[:8]}"
    )
    sip_transport = (
        req.sipTransport or sip_spec.transport or settings.sip_default_transport or "udp"
    ).lower()
    if sip_transport not in ("udp", "tcp", "tls"):
        raise HTTPException(status_code=400, detail="sipTransport must be one of: udp, tcp, tls")
    activate = start.activate
    activate.sipUser = sip_user
    activate.sipDomain = sip_domain
    activate.sipPassword = req.sipPassword if sip_overrides else None
    activate.sipTransport = sip_transport
    activate.sipDialoutUri = req.sipDialoutUri if sip_overrides else None
    start.response.sipUri = f"sip:{sip_user}@{sip_domain}"
    start.response.sipDomain = sip_domain
    start.response.sipTransport = sip_transport
