"""Call-transfer target validation shared by the session API and the agent CRD (S1)."""

from __future__ import annotations

import re

_TRANSFER_E164 = re.compile(r"^(?:tel:)?\+[1-9][0-9]{1,14}$")
_TRANSFER_EXTENSION = re.compile(r"^[0-9*#]{2,15}$")
_TRANSFER_SIP_URI = re.compile(
    r"^sips?:[A-Za-z0-9._~+\-!$&'()*,=%]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?"
    r"(?:;[A-Za-z0-9._\-]+(?:=[A-Za-z0-9._\-]+)?){0,8}$"
)


def normalize_transfer_target(value: str) -> str:
    """Validate a call-transfer target and return it stripped; raises ``ValueError``."""
    target = value.strip()
    if not (
        _TRANSFER_E164.match(target)
        or _TRANSFER_EXTENSION.match(target)
        or _TRANSFER_SIP_URI.match(target)
    ):
        raise ValueError(
            "transferTo must be E.164 (+15551234567), tel:+E.164, a dial extension, "
            "or a sip:/sips: URI"
        )
    return target


__all__ = ["normalize_transfer_target"]
