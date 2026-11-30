"""Redis key conventions for short-lived, non-cluster Gateway state.

Warm-pool state is not here: it lives only in the agent pods' labels
(docs/design/pool-state-in-kubernetes.md, :mod:`voiceplane_common.podstate`).
"""

from __future__ import annotations


def ws_token_used_key(jti: str) -> str:
    return f"voiceplane:wstoken:{jti}"
