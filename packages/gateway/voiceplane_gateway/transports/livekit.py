"""LiveKit room provisioning, JWT access token minting and the session-start step."""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from dataclasses import dataclass

import httpx
import jwt
from fastapi import HTTPException

from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url
from voiceplane_gateway.transports.session import SessionStart, collect_transport_config

logger = logging.getLogger("voiceplane_gateway.transports.livekit")


@dataclass
class LiveKitSessionCredentials:
    room_name: str
    client_url: str
    internal_url: str
    user_token: str
    bot_token: str


def _mint(
    api_key: str,
    api_secret: str,
    ttl_seconds: int,
    grants: dict[str, object],
    *,
    jti: bool = True,
    **claims: object,
) -> str:
    """Sign a LiveKit HS256 access token: issuer, validity window, ``grants`` and ``claims``."""
    now = int(time.time())
    payload: dict[str, object] = {"iss": api_key, **claims, "nbf": now, "exp": now + ttl_seconds}
    if jti:
        payload["jti"] = secrets.token_hex(8)
    return jwt.encode({**payload, **grants}, api_secret, algorithm="HS256")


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
    video_grants: dict[str, object] = {
        "roomJoin": True,
        "room": room_name,
        "canPublish": can_publish,
        "canSubscribe": can_subscribe,
        "canPublishData": can_publish_data,
    }
    if room_create:
        video_grants["roomCreate"] = True
    return _mint(
        api_key,
        api_secret,
        ttl_seconds,
        {"video": video_grants},
        sub=identity,
        name=name or identity,
    )


def mint_livekit_egress_token(api_key: str, api_secret: str, ttl_seconds: int = 300) -> str:
    """Mint a LiveKit HS256 JWT with ``roomRecord`` grant for EgressService RPCs."""
    return _mint(api_key, api_secret, ttl_seconds, {"video": {"roomRecord": True}})


def mint_livekit_sip_token(api_key: str, api_secret: str, ttl_seconds: int = 300) -> str:
    """Mint a LiveKit HS256 JWT with ``sip.admin`` grant for LiveKit SIPService RPCs."""
    return _mint(api_key, api_secret, ttl_seconds, {"sip": {"admin": True, "call": True}})


def _mint_room_admin_token(api_key: str, api_secret: str) -> str:
    """Short-lived ``roomCreate`` token for the RoomService RPCs (no ``jti``)."""
    return _mint(api_key, api_secret, 60, {"video": {"roomCreate": True}}, jti=False)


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
        *,
        restrict_outbound: bool = False,
        allow_internal_hosts: list[str] | None = None,
    ) -> None:
        self.client_url = client_url.rstrip("/")
        self.internal_url = (internal_url or client_url).rstrip("/")
        self.api_key = api_key
        self.api_secret = api_secret
        # Tenant-supplied LiveKit servers are reached only through the SSRF-checked client (H9)
        self.restrict_outbound = restrict_outbound
        self.allow_internal_hosts = allow_internal_hosts

    def _client(self, timeout: float) -> httpx.AsyncClient:
        if self.restrict_outbound:
            return safe_async_client(self.allow_internal_hosts, timeout=timeout)
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    async def provision(
        self,
        session_id: str,
        agent_name: str,
        room_name: str | None = None,
        participant_identity: str | None = None,
        ttl_seconds: int = 3600,
    ) -> LiveKitSessionCredentials:
        room = room_name or f"voiceplane-{agent_name}-{session_id[:12]}"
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

    async def _twirp(
        self, service: str, method: str, token: str, payload: dict[str, object], timeout: float
    ) -> dict[str, object]:
        """POST one Twirp RPC to the server's internal URL; raises on HTTP errors."""
        async with self._client(timeout) as client:
            resp = await client.post(
                f"{_ws_to_http(self.internal_url)}/twirp/{service}/{method}",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
            resp.raise_for_status()
            return dict(resp.json())

    async def _room_rpc_best_effort(
        self, method: str, room_name: str, payload: dict[str, object]
    ) -> None:
        token = _mint_room_admin_token(self.api_key, self.api_secret)
        try:
            await self._twirp("livekit.RoomService", method, token, payload, 3.0)
        except Exception as exc:
            logger.debug("LiveKit %s best-effort skipped (%s): %s", method, room_name, exc)

    async def _ensure_room_best_effort(self, room_name: str) -> None:
        await self._room_rpc_best_effort(
            "CreateRoom",
            room_name,
            {"name": room_name, "empty_timeout": 300, "max_participants": 10},
        )

    async def delete_room_best_effort(self, room_name: str) -> None:
        """Best-effort Twirp DeleteRoom call to disconnect any lingering bot/client."""
        await self._room_rpc_best_effort("DeleteRoom", room_name, {"room": room_name})

    async def start_room_recording(
        self,
        room_name: str,
        filepath: str | None = None,
        audio_only: bool = True,
    ) -> dict[str, object]:
        """Trigger LiveKit Egress StartRoomCompositeEgress via Twirp RPC."""
        payload: dict[str, object] = {
            "room_name": room_name,
            "audio_only": audio_only,
            "file": {
                "file_type": "OGG" if audio_only else "MP4",
                "filepath": filepath or f"recordings/{room_name}.{'ogg' if audio_only else 'mp4'}",
            },
        }
        return await self._egress_rpc("StartRoomCompositeEgress", payload)

    async def stop_room_recording(self, egress_id: str) -> dict[str, object]:
        """Stop an active LiveKit Egress recording via Twirp RPC."""
        return await self._egress_rpc("StopEgress", {"egress_id": egress_id})

    async def _egress_rpc(self, method: str, payload: dict[str, object]) -> dict[str, object]:
        token = mint_livekit_egress_token(self.api_key, self.api_secret)
        return await self._twirp("livekit.Egress", method, token, payload, 10.0)

    # ---------- LiveKit SIP Trunking & Dispatch Rules ----------

    async def _sip_rpc(self, method: str, payload: dict[str, object]) -> dict[str, object]:
        token = mint_livekit_sip_token(self.api_key, self.api_secret)
        return await self._twirp("livekit.SIP", method, token, payload, 10.0)

    async def list_sip_inbound_trunks(self) -> list[dict[str, object]]:
        res = await self._sip_rpc("ListSIPInboundTrunk", {})
        items = res.get("items")
        return list(items) if isinstance(items, list) else []

    async def create_sip_inbound_trunk(
        self,
        name: str,
        numbers: list[str],
        allowed_addresses: list[str] | None = None,
        auth_username: str | None = None,
        auth_password: str | None = None,
    ) -> dict[str, object]:
        trunk: dict[str, object] = {"name": name, "numbers": numbers}
        if allowed_addresses:
            trunk["allowed_addresses"] = allowed_addresses
        if auth_username:
            trunk["auth_username"] = auth_username
        if auth_password:
            trunk["auth_password"] = auth_password
        return await self._sip_rpc("CreateSIPInboundTrunk", {"trunk": trunk})

    async def delete_sip_trunk(self, sip_trunk_id: str) -> dict[str, object]:
        return await self._sip_rpc("DeleteSIPTrunk", {"sip_trunk_id": sip_trunk_id})

    async def list_sip_dispatch_rules(self) -> list[dict[str, object]]:
        res = await self._sip_rpc("ListSIPDispatchRule", {})
        items = res.get("items")
        return list(items) if isinstance(items, list) else []

    async def create_sip_dispatch_rule(
        self,
        name: str,
        room_prefix: str = "sip-",
        trunk_ids: list[str] | None = None,
        agent_name: str | None = None,
        pin: str | None = None,
    ) -> dict[str, object]:
        individual: dict[str, object] = {"room_prefix": room_prefix}
        if pin:
            individual["pin"] = pin
        payload: dict[str, object] = {
            "name": name,
            "rule": {"dispatch_rule_individual": individual},
            "trunk_ids": trunk_ids or [],
        }
        if agent_name:
            payload["metadata"] = json.dumps({"agentName": agent_name}, separators=(",", ":"))
        return await self._sip_rpc("CreateSIPDispatchRule", payload)

    async def delete_sip_dispatch_rule(self, sip_dispatch_rule_id: str) -> dict[str, object]:
        return await self._sip_rpc(
            "DeleteSIPDispatchRule", {"sip_dispatch_rule_id": sip_dispatch_rule_id}
        )


# ---------- Session start ----------

LIVEKIT_ROOM_NS_SEPARATOR = "_"
_ROOM_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def livekit_room_for(namespace: str, room: str) -> str:
    """Tenant-scoped LiveKit room name. Kubernetes namespace names cannot contain ``_``, so the
    first separator unambiguously ends the namespace part."""
    return f"{namespace}{LIVEKIT_ROOM_NS_SEPARATOR}{room}"


def livekit_room_lock_key(room_name: str) -> str:
    return f"voiceplane:lkroom:{room_name}"


async def _session_provisioner(start: SessionStart) -> LiveKitProvisioner:
    """The platform provisioner, or one for the agent's own LiveKit server (H9: SSRF-checked)."""
    ctx = start.ctx
    lk_spec = start.spec.transports.livekit
    lk_cfg = await collect_transport_config(start, explicit_secret_ref=lk_spec.secretRef)
    custom_lk_url = (lk_spec.url or lk_cfg.get("LIVEKIT_URL") or "").strip()
    if not (custom_lk_url or lk_spec.secretRef):
        return ctx.livekit
    if not custom_lk_url.startswith(("ws://", "wss://", "http://", "https://")):
        raise HTTPException(
            status_code=400,
            detail=(
                "Custom LiveKit transport requires a valid ws:// or wss:// URL "
                "(spec.transports.livekit.url or LIVEKIT_URL)"
            ),
        )
    custom_lk_key = (lk_cfg.get("LIVEKIT_API_KEY") or "").strip()
    custom_lk_secret = (lk_cfg.get("LIVEKIT_API_SECRET") or "").strip()
    if not custom_lk_key or not custom_lk_secret:
        raise HTTPException(
            status_code=400,
            detail=(
                "Custom LiveKit transport requires LIVEKIT_API_KEY and "
                "LIVEKIT_API_SECRET in the agent's secretRef or secretRefs"
            ),
        )
    custom_lk_internal = (
        lk_spec.internalUrl or lk_cfg.get("LIVEKIT_INTERNAL_URL") or custom_lk_url
    ).strip()
    allow_hosts = ctx.settings.parsed_allowed_internal_hosts()
    try:
        # Static checks now; every actual connection is re-checked by the
        # SSRF-safe client (restrict_outbound) so DNS rebinding can't bypass it.
        await validate_outbound_url(
            _ws_to_http(custom_lk_internal),
            allow_internal_hosts=allow_hosts,
            resolve_dns=False,
        )
    except SSRFBlockedError as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid LiveKit internal URL: {exc}"
        ) from exc
    return LiveKitProvisioner(
        client_url=custom_lk_url,
        internal_url=custom_lk_internal,
        api_key=custom_lk_key,
        api_secret=custom_lk_secret,
        restrict_outbound=True,
        allow_internal_hosts=allow_hosts,
    )


async def prepare(start: SessionStart) -> None:
    """Lock a tenant-scoped room, provision it and mint the bot and user tokens."""
    req, ns, session_id = start.req, start.namespace, start.session_id
    if req.livekitRoomName:
        raw_room = req.livekitRoomName.strip()
        if not _ROOM_NAME_RE.match(raw_room):
            raise HTTPException(
                status_code=400,
                detail="Invalid livekitRoomName format (allowed: [a-zA-Z0-9_-], max 64 chars)",
            )
        # C4: always prefix, never trust a caller-supplied prefix, and separate with "_", which
        # cannot occur in a namespace name, so "acme" + "prod-x" can never name the same room
        # as "acme-prod" + "x".
        scoped_room = livekit_room_for(ns, raw_room)
    else:
        scoped_room = livekit_room_for(ns, f"{start.agent_name}-{session_id[:12]}")

    room_ttl = start.spec.session.maxDurationSeconds + 300
    acquired = await start.ctx.redis.set(
        livekit_room_lock_key(scoped_room), session_id, nx=True, ex=room_ttl
    )
    if not acquired:
        raise HTTPException(status_code=409, detail="Requested LiveKit room is already active")
    start.locked_livekit_room = scoped_room

    provisioner = await _session_provisioner(start)
    creds = await provisioner.provision(
        session_id=session_id,
        agent_name=start.agent_name,
        room_name=scoped_room,
        participant_identity=req.livekitParticipantIdentity,
        ttl_seconds=room_ttl,
    )
    start.activate.livekitUrl = creds.internal_url
    start.activate.livekitToken = creds.bot_token
    start.activate.roomName = creds.room_name
    start.response.livekitUrl = creds.client_url
    start.response.livekitToken = creds.user_token
    start.response.roomName = creds.room_name
