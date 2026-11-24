"""Generic WebRTC / SmallWebRTC ICE/TURN server resolution and dynamic credential fetchers.

Supports:
- Free public STUN servers (Google, Cloudflare, etc.)
- Static custom STUN/TURN servers via CRD spec, Kubernetes Secrets, or per-session override
- Dynamic TURN credential APIs:
  * Metered.ca Open Relay (free tier)
  * Cloudflare Realtime / Calls TURN (free tier)
  * Xirsys WebRTC ICE API
  * Twilio Network Traversal Service (NTS)
  * Any generic HTTPS JSON endpoint returning ``RTCIceServer[]`` or ``{"iceServers": [...]}``
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

import httpx
from pipecat_k8s_common.crd import PipecatAgentSpec

from pipecat_k8s_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url

logger = logging.getLogger("pipecat_k8s_gateway.transports.smallwebrtc")

_ALLOWED_ICE_SCHEMES = ("stun:", "stuns:", "turn:", "turns:")
_SAFE_SLUG_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")


def normalize_ice_servers(raw: Any) -> list[dict[str, Any]]:
    """Validate and normalize raw RTCIceServer entries (accepts ``url`` or ``urls``)."""
    while isinstance(raw, dict):
        # Unwrap common API envelopes: {"iceServers": ...}, {"ice_servers": ...}, {"v": {...}}
        if "iceServers" in raw:
            raw = raw["iceServers"]
        elif "ice_servers" in raw:
            raw = raw["ice_servers"]
        elif isinstance(raw.get("v"), dict) and "iceServers" in raw["v"]:
            raw = raw["v"]["iceServers"]
        else:
            raw = [raw]
            break

    if not isinstance(raw, list):
        return []

    normalized: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            url = item.strip()
            if url.lower().startswith(_ALLOWED_ICE_SCHEMES):
                normalized.append({"urls": [url]})
            continue
        if not isinstance(item, dict):
            continue
        raw_urls = item.get("urls") if "urls" in item else item.get("url")
        if isinstance(raw_urls, str):
            url_list = [u.strip() for u in raw_urls.split(",") if u.strip()]
        elif isinstance(raw_urls, list):
            url_list = [str(u).strip() for u in raw_urls if str(u).strip()]
        else:
            url_list = []

        valid_urls = [u for u in url_list if u.lower().startswith(_ALLOWED_ICE_SCHEMES)]
        if not valid_urls:
            continue

        entry: dict[str, Any] = {"urls": valid_urls}
        if item.get("username"):
            entry["username"] = str(item["username"])
        if item.get("credential"):
            entry["credential"] = str(item["credential"])
        if item.get("credentialType"):
            entry["credentialType"] = str(item["credentialType"])
        normalized.append(entry)
    return normalized


def parse_ice_servers_from_mapping(
    data: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build client & internal ICE server lists from Secret / env key-value mappings."""
    client_servers: list[dict[str, Any]] = []
    internal_servers: list[dict[str, Any]] = []

    raw_json = (data.get("WEBRTC_ICE_SERVERS_JSON") or "").strip()
    if raw_json:
        try:
            client_servers.extend(normalize_ice_servers(json.loads(raw_json)))
        except Exception as exc:
            logger.warning("Failed to parse WEBRTC_ICE_SERVERS_JSON: %s", exc)

    raw_internal_json = (data.get("WEBRTC_INTERNAL_ICE_SERVERS_JSON") or "").strip()
    if raw_internal_json:
        try:
            internal_servers.extend(normalize_ice_servers(json.loads(raw_internal_json)))
        except Exception as exc:
            logger.warning("Failed to parse WEBRTC_INTERNAL_ICE_SERVERS_JSON: %s", exc)

    stun_raw = (data.get("STUN_URLS") or data.get("STUN_URL") or "").strip()
    if stun_raw:
        stun_urls = [
            u.strip()
            for u in stun_raw.split(",")
            if u.strip().lower().startswith(("stun:", "stuns:"))
        ]
        if stun_urls:
            client_servers.append({"urls": stun_urls})

    turn_raw = (data.get("TURN_URLS") or data.get("TURN_URL") or "").strip()
    if turn_raw:
        turn_urls = [
            u.strip()
            for u in turn_raw.split(",")
            if u.strip().lower().startswith(("turn:", "turns:"))
        ]
        if turn_urls:
            turn_entry: dict[str, Any] = {"urls": turn_urls}
            if data.get("TURN_USERNAME"):
                turn_entry["username"] = data["TURN_USERNAME"].strip()
            if data.get("TURN_CREDENTIAL"):
                turn_entry["credential"] = data["TURN_CREDENTIAL"].strip()
            client_servers.append(turn_entry)

    return client_servers, internal_servers


def _detect_dynamic_provider(
    explicit_provider: str | None,
    credentials_url: str | None,
    config: Mapping[str, str],
) -> str | None:
    provider = (explicit_provider or config.get("WEBRTC_ICE_PROVIDER") or "").strip().lower()
    if provider in ("static", "none"):
        return None
    if provider in ("metered", "cloudflare", "xirsys", "twilio", "custom_url"):
        return provider
    if credentials_url or (config.get("WEBRTC_ICE_CREDENTIALS_URL") or "").strip():
        return "custom_url"
    if (config.get("METERED_API_KEY") and config.get("METERED_APP_NAME")) or config.get(
        "METERED_CREDENTIALS_URL"
    ):
        return "metered"
    if (
        config.get("CLOUDFLARE_TURN_KEY_ID") or config.get("CLOUDFLARE_TURN_TOKEN_ID")
    ) and config.get("CLOUDFLARE_TURN_API_TOKEN"):
        return "cloudflare"
    if (
        config.get("XIRSYS_IDENT")
        and config.get("XIRSYS_SECRET")
        and config.get("XIRSYS_CHANNEL")
    ):
        return "xirsys"
    if (
        (config.get("TWILIO_NTS_ENABLED") or "").strip().lower() == "true"
        and config.get("TWILIO_ACCOUNT_SID")
        and config.get("TWILIO_AUTH_TOKEN")
    ):
        return "twilio"
    return None


async def fetch_dynamic_ice_servers(
    *,
    provider: str | None = None,
    credentials_url: str | None = None,
    config: Mapping[str, str] | None = None,
    allow_internal_hosts: list[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Fetch short-lived STUN/TURN ICE server credentials from a supported external site."""
    cfg = config or {}
    resolved = _detect_dynamic_provider(provider, credentials_url, cfg)
    if not resolved:
        return []

    method = "GET"
    url = ""
    headers: dict[str, str] = {"Accept": "application/json"}
    json_body: dict[str, Any] | None = None
    auth: tuple[str, str] | None = None

    if resolved == "metered":
        direct_url = (cfg.get("METERED_CREDENTIALS_URL") or "").strip()
        if direct_url:
            url = direct_url
        else:
            app = (cfg.get("METERED_APP_NAME") or "").strip()
            api_key = (cfg.get("METERED_API_KEY") or "").strip()
            if not app or not api_key or not _SAFE_SLUG_RE.match(app):
                raise ValueError(
                    "Metered TURN requires valid METERED_APP_NAME and METERED_API_KEY"
                )
            url = f"https://{app}.metered.live/api/v1/turn/credentials?apiKey={api_key}"

    elif resolved == "cloudflare":
        key_id = (
            cfg.get("CLOUDFLARE_TURN_KEY_ID") or cfg.get("CLOUDFLARE_TURN_TOKEN_ID") or ""
        ).strip()
        api_token = (cfg.get("CLOUDFLARE_TURN_API_TOKEN") or "").strip()
        if not key_id or not api_token or not _SAFE_SLUG_RE.match(key_id):
            raise ValueError(
                "Cloudflare TURN requires valid CLOUDFLARE_TURN_KEY_ID "
                "and CLOUDFLARE_TURN_API_TOKEN"
            )
        ttl_raw = (cfg.get("CLOUDFLARE_TURN_TTL") or "86400").strip()
        try:
            ttl = max(60, min(86400, int(ttl_raw)))
        except ValueError:
            ttl = 86400
        method = "POST"
        url = (
            f"https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}"
            "/credentials/generate-ice-servers"
        )
        headers["Authorization"] = f"Bearer {api_token}"
        json_body = {"ttl": ttl}

    elif resolved == "xirsys":
        ident = (cfg.get("XIRSYS_IDENT") or "").strip()
        secret = (cfg.get("XIRSYS_SECRET") or "").strip()
        channel = (cfg.get("XIRSYS_CHANNEL") or "").strip().lstrip("/")
        host = (cfg.get("XIRSYS_HOST") or "global.xirsys.net").strip()
        if not ident or not secret or not channel or not _SAFE_SLUG_RE.match(host):
            raise ValueError("Xirsys requires XIRSYS_IDENT, XIRSYS_SECRET, and XIRSYS_CHANNEL")
        method = "PUT"
        url = f"https://{host}/_turn/{channel}"
        auth = (ident, secret)
        json_body = {"format": "urls"}

    elif resolved == "twilio":
        sid = (cfg.get("TWILIO_ACCOUNT_SID") or "").strip()
        token = (cfg.get("TWILIO_AUTH_TOKEN") or "").strip()
        if not sid or not token or not _SAFE_SLUG_RE.match(sid):
            raise ValueError("Twilio NTS requires TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN")
        method = "POST"
        url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Tokens.json"
        auth = (sid, token)

    elif resolved == "custom_url":
        url = (credentials_url or cfg.get("WEBRTC_ICE_CREDENTIALS_URL") or "").strip()
        if not url:
            return []
        api_key = (cfg.get("WEBRTC_ICE_API_KEY") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

    if not url:
        return []

    if transport is None:
        try:
            await validate_outbound_url(url, allow_internal_hosts=allow_internal_hosts)
        except SSRFBlockedError as exc:
            raise ValueError(f"Blocked ICE credentials URL: {exc}") from exc

    client_cm = (
        httpx.AsyncClient(timeout=5.0, transport=transport, follow_redirects=False)
        if transport is not None
        else safe_async_client(allow_internal_hosts, timeout=5.0)
    )
    async with client_cm as client:
        resp = await client.request(
            method, url, headers=headers, json=json_body, auth=auth
        )
        resp.raise_for_status()
        payload = resp.json()

    return normalize_ice_servers(payload)


def resolve_ice_servers(
    spec: PipecatAgentSpec, default_ice_servers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return client-facing ICE/TURN servers for browser or external WebRTC peers."""
    if spec.transports.smallwebrtc.iceServers:
        return spec.transports.smallwebrtc.iceServers
    return default_ice_servers


def resolve_internal_ice_servers(
    spec: PipecatAgentSpec, default_internal_ice_servers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return pod-facing ICE/TURN servers (allows separate TURN host inside NAT/kind)."""
    if spec.transports.smallwebrtc.internalIceServers:
        return spec.transports.smallwebrtc.internalIceServers
    if spec.transports.smallwebrtc.iceServers:
        return spec.transports.smallwebrtc.iceServers
    return default_internal_ice_servers


async def resolve_session_ice_servers(
    *,
    spec: PipecatAgentSpec,
    default_ice_servers: list[dict[str, Any]],
    default_internal_ice_servers: list[dict[str, Any]],
    default_credentials_url: str = "",
    request_ice_servers: list[dict[str, Any]] | None = None,
    secret_config: Mapping[str, str] | None = None,
    allow_internal_hosts: list[str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve ``(client_ice_servers, pod_internal_ice_servers)`` with full precedence.

    Precedence for client ICE servers:
      1. Explicit per-session ``request_ice_servers``
      2. Dynamic external ICE/TURN credentials (Metered, Cloudflare, Xirsys, Twilio NTS, custom URL)
      3. Secret/env-backed static ICE servers (``WEBRTC_ICE_SERVERS_JSON``, ``STUN_URLS``, etc.)
      4. Agent CRD ``spec.transports.smallwebrtc.iceServers``
      5. Gateway default ``PIPECAT_ICE_SERVERS_JSON``
    """
    cfg = secret_config or {}
    sw = spec.transports.smallwebrtc

    # 1. Per-session override
    if request_ice_servers:
        req_norm = normalize_ice_servers(request_ice_servers)
        if req_norm:
            pod_override = (
                normalize_ice_servers(sw.internalIceServers)
                if sw.internalIceServers
                else req_norm
            )
            return req_norm, pod_override

    secret_client, secret_internal = parse_ice_servers_from_mapping(cfg)

    # 2. Dynamic ICE provider credentials (best-effort fallback to static on transient failure
    #    unless explicitly requested without static fallback)
    dynamic_servers: list[dict[str, Any]] = []
    cred_url = (
        sw.iceCredentialsUrl
        or cfg.get("WEBRTC_ICE_CREDENTIALS_URL")
        or default_credentials_url
    )
    if _detect_dynamic_provider(sw.iceProvider, cred_url, cfg):
        try:
            dynamic_servers = await fetch_dynamic_ice_servers(
                provider=sw.iceProvider,
                credentials_url=cred_url,
                config=cfg,
                allow_internal_hosts=allow_internal_hosts,
                transport=transport,
            )
        except Exception as exc:
            logger.warning("Dynamic WebRTC ICE credential fetch failed: %s", exc)
            if not (secret_client or sw.iceServers or default_ice_servers):
                raise

    # Merge client ICE servers by precedence
    if dynamic_servers:
        client_ice = dynamic_servers + secret_client
    elif secret_client:
        client_ice = secret_client
    elif sw.iceServers:
        client_ice = normalize_ice_servers(sw.iceServers) or sw.iceServers
    else:
        client_ice = default_ice_servers

    # Resolve pod-facing ICE servers (preserves split-horizon Coturn in kind/NAT)
    if sw.internalIceServers:
        pod_ice = normalize_ice_servers(sw.internalIceServers) or sw.internalIceServers
    elif secret_internal:
        pod_ice = secret_internal
    elif dynamic_servers or secret_client or sw.iceServers:
        pod_ice = client_ice
    else:
        pod_ice = default_internal_ice_servers

    return client_ice, pod_ice
