"""LiveKit room provisioning and JWT access token minting."""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass

import httpx
import jwt

logger = logging.getLogger("pipecat_k8s_gateway.transports.livekit")


@dataclass
class LiveKitSessionCredentials:
    room_name: str
    client_url: str
    internal_url: str
    user_token: str
    bot_token: str


def mint_livekit_token(
    api_key: str,
    api_secret: str,
    identity: str,
    room_name: str,
    name: str | None = None,
    ttl_seconds: int = 3600,
    can_publish: bool = True,
    can_subscribe: bool = True,
    can_publish_data: bool = True,
    room_create: bool = False,
) -> str:
    """Mint a LiveKit-compatible HS256 JWT access token."""
    now = int(time.time())
    video_grants: dict[str, object] = {
        "roomJoin": True,
        "room": room_name,
        "canPublish": can_publish,
        "canSubscribe": can_subscribe,
        "canPublishData": can_publish_data,
    }
    if room_create:
        video_grants["roomCreate"] = True

    claims = {
        "iss": api_key,
        "sub": identity,
        "name": name or identity,
        "nbf": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_hex(8),
        "video": video_grants,
    }
    return jwt.encode(claims, api_secret, algorithm="HS256")


def _ws_to_http(url: str) -> str:
    if url.startswith("wss://"):
        return "https://" + url[len("wss://") :]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://") :]
    return url


class LiveKitProvisioner:
    """Provisions LiveKit rooms and bot/user JWT tokens for Pipecat sessions."""

    def __init__(
        self,
        client_url: str,
        internal_url: str,
        api_key: str,
        api_secret: str,
    ) -> None:
        self.client_url = client_url.rstrip("/")
        self.internal_url = (internal_url or client_url).rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret

    async def provision(
        self,
        session_id: str,
        agent_name: str,
        room_name: str | None = None,
        participant_identity: str | None = None,
        ttl_seconds: int = 3600,
    ) -> LiveKitSessionCredentials:
        room = room_name or f"pipecat-{agent_name}-{session_id[:12]}"
        user_id = participant_identity or f"user-{session_id[:8]}"
        bot_id = f"agent-{agent_name}-{session_id[:8]}"

        # Best-effort Twirp CreateRoom call (LiveKit also auto-creates on join)
        await self._ensure_room_best_effort(room)

        user_token = mint_livekit_token(
            api_key=self.api_key,
            api_secret=self.api_secret,
            identity=user_id,
            name=user_id,
            room_name=room,
            ttl_seconds=ttl_seconds,
        )
        bot_token = mint_livekit_token(
            api_key=self.api_key,
            api_secret=self.api_secret,
            identity=bot_id,
            name=f"{agent_name} (AI)",
            room_name=room,
            ttl_seconds=ttl_seconds,
            room_create=True,
        )
        return LiveKitSessionCredentials(
            room_name=room,
            client_url=self.client_url,
            internal_url=self.internal_url,
            user_token=user_token,
            bot_token=bot_token,
        )

    async def _ensure_room_best_effort(self, room_name: str) -> None:
        http_base = _ws_to_http(self.internal_url)
        admin_token = jwt.encode(
            {
                "iss": self.api_key,
                "nbf": int(time.time()),
                "exp": int(time.time()) + 60,
                "video": {"roomCreate": True},
            },
            self.api_secret,
            algorithm="HS256",
        )
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                await client.post(
                    f"{http_base}/twirp/livekit.RoomService/CreateRoom",
                    headers={"Authorization": f"Bearer {admin_token}"},
                    json={"name": room_name, "empty_timeout": 300, "max_participants": 10},
                )
        except Exception as exc:
            logger.debug("LiveKit CreateRoom best-effort skipped (%s): %s", room_name, exc)
