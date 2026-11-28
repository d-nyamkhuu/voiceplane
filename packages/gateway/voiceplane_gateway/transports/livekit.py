"""LiveKit room provisioning, JWT access token minting and the session-start step."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import jwt
from fastapi import HTTPException
from voiceplane_common.auth import constant_time_compare
from voiceplane_common.crd import VoiceAgentSpec

from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url
from voiceplane_gateway.transports.session import (
    SessionStart,
    collect_agent_secret_config,
)

if TYPE_CHECKING:
    from voiceplane_gateway.context import GatewayContext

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


def mint_livekit_sip_token(
    api_key: str,
    api_secret: str,
    ttl_seconds: int = 300,
    *,
    room_name: str | None = None,
) -> str:
    """Mint a LiveKit HS256 JWT for LiveKit SIPService RPCs.

    When ``room_name`` is supplied (required for ``TransferSIPParticipant``), includes
    ``video.roomAdmin`` scoped to that room.
    """
    grants: dict[str, object] = {"sip": {"admin": True, "call": True}}
    if room_name:
        grants["video"] = {"roomAdmin": True, "room": room_name}
    return _mint(api_key, api_secret, ttl_seconds, grants)


def _mint_room_admin_token(
    api_key: str, api_secret: str, room_name: str | None = None
) -> str:
    """Short-lived ``roomCreate``/``roomAdmin`` token for RoomService RPCs (no ``jti``)."""
    video: dict[str, object] = {"roomCreate": True, "roomAdmin": True, "roomList": True}
    if room_name:
        video["room"] = room_name
    return _mint(api_key, api_secret, 60, {"video": video}, jti=False)


def verify_livekit_webhook_jwt(
    raw_body: bytes,
    authorization: str | None,
    api_key: str,
    api_secret: str,
) -> dict[str, Any]:
    """Verify LiveKit Webhook Authorization JWT + SHA-256 body digest (base64 or hex)."""
    if not authorization or not authorization.strip():
        raise HTTPException(status_code=401, detail="Missing LiveKit webhook Authorization header")
    raw_tok = authorization.strip()
    if raw_tok.lower().startswith("bearer "):
        raw_tok = raw_tok.split(" ", 1)[1].strip()
    try:
        claims = jwt.decode(
            raw_tok,
            api_secret,
            algorithms=["HS256"],
            issuer=api_key,
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid LiveKit webhook JWT signature"
        ) from exc

    claim_sha = str(claims.get("sha256") or "").strip()
    if not claim_sha:
        raise HTTPException(status_code=401, detail="Missing sha256 claim in LiveKit webhook JWT")

    digest = hashlib.sha256(raw_body).digest()
    b64_std = base64.b64encode(digest).decode("ascii")
    b64_url = base64.urlsafe_b64encode(digest).decode("ascii")
    hex_dig = digest.hex()
    valid_forms = (
        b64_std,
        b64_std.rstrip("="),
        b64_url,
        b64_url.rstrip("="),
    )
    matched = any(constant_time_compare(claim_sha, cand) for cand in valid_forms) or (
        constant_time_compare(claim_sha.lower(), hex_dig)
    )
    if not matched:
        raise HTTPException(status_code=401, detail="LiveKit webhook sha256 body mismatch")
    return dict(claims)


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

    async def list_participants(self, room_name: str) -> list[dict[str, object]]:
        """List active participants in ``room_name`` via LiveKit RoomService."""
        token = _mint_room_admin_token(self.api_key, self.api_secret, room_name=room_name)
        res = await self._twirp(
            "livekit.RoomService", "ListParticipants", token, {"room": room_name}, 5.0
        )
        items = res.get("participants")
        return list(items) if isinstance(items, list) else []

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

    async def _sip_rpc(
        self, method: str, payload: dict[str, object], *, room_name: str | None = None
    ) -> dict[str, object]:
        token = mint_livekit_sip_token(self.api_key, self.api_secret, room_name=room_name)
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
        metadata: str | None = None,
    ) -> dict[str, object]:
        trunk: dict[str, object] = {"name": name, "numbers": numbers}
        if allowed_addresses:
            trunk["allowed_addresses"] = allowed_addresses
        if auth_username:
            trunk["auth_username"] = auth_username
        if auth_password:
            trunk["auth_password"] = auth_password
        if metadata:
            trunk["metadata"] = metadata
        return await self._sip_rpc("CreateSIPInboundTrunk", {"trunk": trunk})

    async def list_sip_outbound_trunks(self) -> list[dict[str, object]]:
        res = await self._sip_rpc("ListSIPOutboundTrunk", {})
        items = res.get("items")
        return list(items) if isinstance(items, list) else []

    async def create_sip_outbound_trunk(
        self,
        name: str,
        address: str,
        numbers: list[str],
        transport: str = "udp",
        auth_username: str | None = None,
        auth_password: str | None = None,
        metadata: str | None = None,
    ) -> dict[str, object]:
        transport_enum = {
            "udp": "SIP_TRANSPORT_UDP",
            "tcp": "SIP_TRANSPORT_TCP",
            "tls": "SIP_TRANSPORT_TLS",
        }.get(transport.lower(), "SIP_TRANSPORT_AUTO")
        trunk: dict[str, object] = {
            "name": name,
            "address": address,
            "numbers": numbers,
            "transport": transport_enum,
        }
        if auth_username:
            trunk["auth_username"] = auth_username
        if auth_password:
            trunk["auth_password"] = auth_password
        if metadata:
            trunk["metadata"] = metadata
        return await self._sip_rpc("CreateSIPOutboundTrunk", {"trunk": trunk})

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
        namespace: str | None = None,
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
        meta_obj: dict[str, str] = {}
        if agent_name:
            meta_obj["agentName"] = agent_name
        if namespace:
            meta_obj["namespace"] = namespace
        if meta_obj:
            payload["metadata"] = json.dumps(meta_obj, separators=(",", ":"))
        return await self._sip_rpc("CreateSIPDispatchRule", payload)

    async def delete_sip_dispatch_rule(self, sip_dispatch_rule_id: str) -> dict[str, object]:
        return await self._sip_rpc(
            "DeleteSIPDispatchRule", {"sip_dispatch_rule_id": sip_dispatch_rule_id}
        )

    async def create_sip_participant(
        self,
        sip_trunk_id: str,
        sip_call_to: str,
        room_name: str,
        *,
        participant_identity: str | None = None,
        participant_name: str | None = None,
        sip_number: str | None = None,
        dtmf: str | None = None,
        play_dialtone: bool = False,
        wait_until_answered: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "sip_trunk_id": sip_trunk_id,
            "sip_call_to": sip_call_to,
            "room_name": room_name,
            "participant_identity": participant_identity or f"sip-{secrets.token_hex(4)}",
            "participant_name": participant_name or sip_call_to,
            "play_dialtone": play_dialtone,
            "wait_until_answered": wait_until_answered,
        }
        if sip_number:
            payload["sip_number"] = sip_number
        if dtmf:
            payload["dtmf"] = dtmf
        if headers:
            payload["headers"] = headers
        return await self._sip_rpc("CreateSIPParticipant", payload, room_name=room_name)

    async def transfer_sip_participant(
        self,
        room_name: str,
        participant_identity: str,
        transfer_to: str,
        *,
        play_dialtone: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        uri = transfer_to.strip()
        if not uri.lower().startswith(("sip:", "sips:", "tel:")):
            uri = f"sip:{uri}" if "@" in uri else f"tel:{uri}"
        payload: dict[str, object] = {
            "room_name": room_name,
            "participant_identity": participant_identity,
            "transfer_to": uri,
            "play_dialtone": play_dialtone,
        }
        if headers:
            payload["headers"] = headers
        return await self._sip_rpc("TransferSIPParticipant", payload, room_name=room_name)


# ---------- Session start ----------

LIVEKIT_ROOM_NS_SEPARATOR = "_"
_ROOM_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def livekit_room_for(namespace: str, room: str) -> str:
    """Tenant-scoped LiveKit room name. Kubernetes namespace names cannot contain ``_``, so the
    first separator unambiguously ends the namespace part."""
    return f"{namespace}{LIVEKIT_ROOM_NS_SEPARATOR}{room}"


def livekit_room_lock_key(room_name: str) -> str:
    return f"voiceplane:lkroom:{room_name}"


def livekit_sip_dispatched_key(room_name: str) -> str:
    return f"voiceplane:lksip_dispatched:{room_name}"


async def _build_custom_livekit_provisioner(
    ctx: GatewayContext, spec: VoiceAgentSpec, namespace: str
) -> LiveKitProvisioner | None:
    lk_spec = spec.transports.livekit
    lk_cfg = await collect_agent_secret_config(
        ctx, spec, namespace, explicit_secret_ref=lk_spec.secretRef
    )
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


async def resolve_agent_livekit_provisioner(
    ctx: GatewayContext, agent_name: str, namespace: str
) -> LiveKitProvisioner | None:
    """Resolve the custom per-agent LiveKitProvisioner if configured, else platform LiveKit."""
    if ctx.k8s.connected:
        try:
            agent = await ctx.k8s.get_agent_cached(agent_name, namespace=namespace)
        except Exception as exc:
            # Never fall back to the platform server here: an agent with its own LiveKit
            # would have its room deletion, transfer or recording sent to the wrong server.
            logger.warning(
                "Could not load agent %s/%s for LiveKit resolution: %s", namespace, agent_name, exc
            )
            raise HTTPException(
                status_code=503, detail="Could not resolve the agent's LiveKit server"
            ) from exc
        if agent is not None:
            # Propagate HTTPException (SSRF / missing custom credentials) instead of silently
            # falling back to the shared platform LiveKit server.
            return await _build_custom_livekit_provisioner(ctx, agent.spec, namespace)
    return ctx.livekit


async def _session_provisioner(start: SessionStart) -> LiveKitProvisioner:
    """The platform provisioner, or one for the agent's own LiveKit server (H9: SSRF-checked)."""
    prov = await _build_custom_livekit_provisioner(start.ctx, start.spec, start.namespace)
    if prov is None:
        raise HTTPException(status_code=400, detail="LiveKit is not enabled on this cluster")
    return prov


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
