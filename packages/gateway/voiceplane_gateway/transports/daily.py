"""Daily WebRTC room and meeting token provisioning (Pipecat Cloud compatibility)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import HTTPException

from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url
from voiceplane_gateway.transports.session import (
    SessionStart,
    collect_agent_secret_config,
)

if TYPE_CHECKING:
    from voiceplane_gateway.context import GatewayContext

logger = logging.getLogger("voiceplane_gateway.transports.daily")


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
            raise ValueError("VOICEPLANE_DAILY_API_KEY must be configured for createDailyRoom=true")

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        exp = int(time.time()) + ttl_seconds
        props = {**(room_properties or {}), "exp": exp}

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

    async def delete_room_best_effort(self, room_name: str) -> None:
        """Best-effort Daily REST room deletion when a session stops."""
        if not self.api_key or not room_name:
            return
        headers = {"Authorization": f"Bearer {self.api_key}"}
        client_cm = (
            safe_async_client(self.allow_internal_hosts, timeout=5.0)
            if self.restrict_outbound
            else httpx.AsyncClient(timeout=5.0, follow_redirects=False)
        )
        try:
            async with client_cm as client:
                await client.delete(f"{self.api_url}/rooms/{room_name}", headers=headers)
        except Exception as exc:
            logger.debug("Daily delete_room best-effort skipped (%s): %s", room_name, exc)


async def resolve_agent_daily_provisioner(
    ctx: GatewayContext, agent_name: str, namespace: str
) -> DailyProvisioner:
    """Resolve a per-agent DailyProvisioner when configured, else the platform DailyProvisioner."""
    if not ctx.k8s.connected:
        return ctx.daily
    try:
        agent = await ctx.k8s.get_agent_cached(agent_name, namespace=namespace)
    except Exception as exc:
        # Never fall back to the platform Daily account on K8s error: an agent with its own
        # Daily API key would have room deletion sent to the wrong account (L-5 / SEC-4).
        logger.warning(
            "Could not load agent %s/%s for Daily resolution: %s", namespace, agent_name, exc
        )
        raise HTTPException(
            status_code=503, detail="Could not resolve the agent's Daily server"
        ) from exc
    if agent is None:
        return ctx.daily
    daily_spec = agent.spec.transports.daily
    daily_cfg = await collect_agent_secret_config(
        ctx, agent.spec, namespace, explicit_secret_ref=daily_spec.secretRef
    )
    custom_daily_key = (daily_cfg.get("DAILY_API_KEY") or "").strip()
    custom_daily_url = (
        (daily_spec.apiUrl or daily_cfg.get("DAILY_API_URL") or "").strip().rstrip("/")
    )
    platform_url = ctx.daily.api_url.rstrip("/")
    if custom_daily_url and custom_daily_url != platform_url and custom_daily_key:
        return DailyProvisioner(
            api_key=custom_daily_key,
            api_url=custom_daily_url,
            restrict_outbound=True,
            allow_internal_hosts=ctx.settings.parsed_allowed_internal_hosts(),
        )
    if custom_daily_key:
        return DailyProvisioner(api_key=custom_daily_key, api_url=platform_url)
    return ctx.daily


async def prepare(start: SessionStart) -> None:
    """Create a Daily room (platform key, or the agent's own key/endpoint) and meeting tokens."""
    ctx = start.ctx
    daily_provisioner = ctx.daily
    daily_spec = start.spec.transports.daily
    daily_cfg = await collect_agent_secret_config(
        ctx, start.spec, start.namespace, explicit_secret_ref=daily_spec.secretRef
    )
    custom_daily_key = (daily_cfg.get("DAILY_API_KEY") or "").strip()
    custom_daily_url = (
        (daily_spec.apiUrl or daily_cfg.get("DAILY_API_URL") or "").strip().rstrip("/")
    )
    platform_url = ctx.daily.api_url.rstrip("/")
    if custom_daily_url and custom_daily_url != platform_url:
        # H1: the platform key is bound to the administrator-configured Daily origin.
        # A tenant-chosen endpoint must come with the tenant's own key.
        if not custom_daily_key:
            raise HTTPException(
                status_code=400,
                detail=(
                    "A custom Daily API URL requires the agent's own DAILY_API_KEY "
                    "(the platform key is only sent to the platform Daily endpoint)"
                ),
            )
        allow_hosts = ctx.settings.parsed_allowed_internal_hosts()
        try:
            await validate_outbound_url(custom_daily_url, allow_internal_hosts=allow_hosts)
        except SSRFBlockedError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid Daily API URL: {exc}") from exc
        daily_provisioner = DailyProvisioner(
            api_key=custom_daily_key,
            api_url=custom_daily_url,
            restrict_outbound=True,
            allow_internal_hosts=allow_hosts,
        )
    elif custom_daily_key:
        daily_provisioner = DailyProvisioner(api_key=custom_daily_key, api_url=platform_url)
    creds = await daily_provisioner.provision(
        session_id=start.session_id,
        room_properties=start.req.dailyRoomProperties,
        ttl_seconds=start.spec.session.maxDurationSeconds + 300,
    )
    start.daily_room_name = creds.room_name
    start.activate.dailyRoom = creds.room_url
    start.activate.dailyToken = creds.bot_token
    start.response.dailyRoom = creds.room_url
    start.response.dailyToken = creds.user_token
