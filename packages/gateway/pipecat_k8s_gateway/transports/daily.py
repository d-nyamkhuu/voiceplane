"""Daily WebRTC room and meeting token provisioning (Pipecat Cloud compatibility)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx

from pipecat_k8s_gateway.ssrf import safe_async_client


@dataclass
class DailySessionCredentials:
    room_url: str
    room_name: str
    user_token: str
    bot_token: str


class DailyProvisioner:
    """Calls Daily REST API to create temporary rooms and user/bot meeting tokens."""

    def __init__(
        self,
        api_key: str,
        api_url: str = "https://api.daily.co/v1",
        *,
        restrict_outbound: bool = False,
        allow_internal_hosts: list[str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_url = api_url.rstrip("/")
        self.restrict_outbound = restrict_outbound
        self.allow_internal_hosts = allow_internal_hosts

    async def provision(
        self,
        session_id: str,
        room_properties: dict[str, Any] | None = None,
        ttl_seconds: int = 3600,
    ) -> DailySessionCredentials:
        if not self.api_key:
            raise ValueError("PIPECAT_DAILY_API_KEY must be configured for createDailyRoom=true")

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        exp = int(time.time()) + ttl_seconds
        props = {"exp": exp, **(room_properties or {})}

        client_cm = (
            safe_async_client(self.allow_internal_hosts, timeout=10.0)
            if self.restrict_outbound
            else httpx.AsyncClient(timeout=10.0, follow_redirects=False)
        )
        async with client_cm as client:
            room_resp = await client.post(
                f"{self.api_url}/rooms",
                headers=headers,
                json={"properties": props},
            )
            room_resp.raise_for_status()
            room_data = room_resp.json()
            room_name = room_data["name"]
            room_url = room_data["url"]

            user_tok_resp = await client.post(
                f"{self.api_url}/meeting-tokens",
                headers=headers,
                json={"properties": {"room_name": room_name, "exp": exp, "is_owner": False}},
            )
            user_tok_resp.raise_for_status()
            bot_tok_resp = await client.post(
                f"{self.api_url}/meeting-tokens",
                headers=headers,
                json={"properties": {"room_name": room_name, "exp": exp, "is_owner": True}},
            )
            bot_tok_resp.raise_for_status()

        return DailySessionCredentials(
            room_url=room_url,
            room_name=room_name,
            user_token=user_tok_resp.json()["token"],
            bot_token=bot_tok_resp.json()["token"],
        )
