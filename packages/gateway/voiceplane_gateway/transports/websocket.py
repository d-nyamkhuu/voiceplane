"""Session-aware WebSocket reverse proxy and multi-provider telephony Media Streams parser."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import Iterator
from html import escape
from typing import Any

import websockets
from fastapi import WebSocket, WebSocketDisconnect
from voiceplane_common.auth import mint_session_token

from voiceplane_gateway.transports.session import SessionStart

logger = logging.getLogger("voiceplane_gateway.transports.ws")


def _extract_agent_and_org_from_dict(custom: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract (agent_name, org_or_namespace) from custom params or `_pipecatCloudServiceHost`."""
    if not isinstance(custom, dict):
        return None, None
    agent_name: str | None = None
    org_name: str | None = None

    raw_agent = custom.get("agent") or custom.get("agentName") or custom.get("agent_name")
    if isinstance(raw_agent, str) and raw_agent.strip():
        agent_name = raw_agent.strip()

    raw_org = custom.get("namespace") or custom.get("org") or custom.get("organization")
    if isinstance(raw_org, str) and raw_org.strip():
        org_name = raw_org.strip()

    service_host = custom.get("_pipecatCloudServiceHost") or custom.get("serviceHost")
    if isinstance(service_host, str) and service_host.strip():
        parts = service_host.strip().split(".", 1)
        if not agent_name and parts[0].strip():
            agent_name = parts[0].strip()
        if not org_name and len(parts) == 2 and parts[1].strip():
            org_name = parts[1].strip()

    return agent_name, org_name


def _decode_client_state(raw: Any) -> dict[str, Any]:
    """Decode Telnyx base64-encoded JSON client_state if present."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        decoded = base64.b64decode(raw).decode("utf-8")
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def extract_agent_from_telephony_frame(
    provider: str, payload: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    """Parse initial telephony handshake frame for all 7 Pipecat telephony serializers.

    Supports Twilio, Telnyx, Plivo, Exotel, Vonage, Jambonz, and Genesys AudioHook,
    including Pipecat Cloud's `_pipecatCloudServiceHost` (`agent.org` -> agent + org)
    as well as explicit `agent` / `agentName` and `namespace` / `org` parameters.
    """
    event = payload.get("event")
    msg_type = payload.get("type")

    # 1. Jambonz listen verb (`type == "session:new"`)
    if provider == "jambonz" or msg_type == "session:new":
        if msg_type != "session:new":
            return None, {}
        customer_data = payload.get("customerData") or {}
        custom = customer_data if isinstance(customer_data, dict) else {}
        agent_name, org_name = _extract_agent_and_org_from_dict(custom)
        if not agent_name or not org_name:
            a2, o2 = _extract_agent_and_org_from_dict(payload)
            agent_name = agent_name or a2
            org_name = org_name or o2
        call_data = {
            "provider": "jambonz",
            "namespace": org_name,
            "call_id": payload.get("call_sid") or payload.get("callSid"),
            "stream_id": payload.get("call_sid"),
            "from_number": payload.get("from"),
            "to_number": payload.get("to"),
            "body": custom,
            "customParameters": custom,
        }
        return agent_name, call_data

    # 2. Genesys Cloud AudioHook (`type == "open"`)
    if provider == "genesys" or msg_type == "open":
        if msg_type != "open":
            return None, {}
        params = payload.get("parameters") or {}
        custom = params.get("customParameters") or params if isinstance(params, dict) else {}
        agent_name, org_name = _extract_agent_and_org_from_dict(
            custom if isinstance(custom, dict) else {}
        )
        if not agent_name or not org_name:
            a2, o2 = _extract_agent_and_org_from_dict(payload)
            agent_name = agent_name or a2
            org_name = org_name or o2
        call_data = {
            "provider": "genesys",
            "namespace": org_name,
            "call_id": params.get("conversationId") or payload.get("id"),
            "stream_id": payload.get("id"),
            "body": custom if isinstance(custom, dict) else {},
            "customParameters": custom if isinstance(custom, dict) else {},
        }
        return agent_name, call_data

    # 3. Vonage Audio Connector (`event == "websocket:connected"` or initial metadata JSON)
    if provider == "vonage" and (event == "websocket:connected" or "content-type" in payload):
        headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        custom = {**payload, **headers}
        agent_name, org_name = _extract_agent_and_org_from_dict(custom)
        call_data = {
            "provider": "vonage",
            "namespace": org_name,
            "call_id": payload.get("call_uuid") or payload.get("conversation_uuid"),
            "stream_id": payload.get("websocket_uuid") or payload.get("stream_id"),
            "body": custom,
            "customParameters": custom,
        }
        return agent_name, call_data

    # 4. Twilio / Telnyx / Plivo / Exotel (`event == "start"`)
    if event != "start":
        return None, {}

    start_obj = payload.get("start") if isinstance(payload.get("start"), dict) else {}
    custom: dict[str, Any] = {}
    for candidate in (
        payload.get("customParameters"),
        payload.get("custom_parameters"),
        start_obj.get("customParameters"),
        start_obj.get("custom_parameters"),
        start_obj.get("extra_headers"),
        _decode_client_state(start_obj.get("client_state") or payload.get("client_state")),
    ):
        if isinstance(candidate, dict):
            custom.update(candidate)

    agent_name, org_name = _extract_agent_and_org_from_dict(custom)
    stream_id = (
        payload.get("streamSid")
        or payload.get("stream_id")
        or start_obj.get("streamSid")
        or start_obj.get("stream_sid")
        or start_obj.get("streamId")
    )
    call_id = (
        start_obj.get("callSid")
        or start_obj.get("call_sid")
        or start_obj.get("call_control_id")
        or start_obj.get("callId")
    )
    call_data = {
        "provider": provider,
        "namespace": org_name,
        "streamSid": stream_id,
        "callSid": call_id,
        "stream_id": stream_id,
        "call_id": call_id,
        "from_number": start_obj.get("from"),
        "to_number": start_obj.get("to"),
        "body": custom,
        "customParameters": custom,
    }
    return agent_name, call_data


def build_telephony_webhook_response(
    provider: str,
    ws_url: str,
    agent_name: str,
    token: str | None = None,
    namespace: str | None = None,
) -> tuple[str, str]:
    """Generate carrier-native inbound call webhook payload (`(body, media_type)`).

    Uses Pipecat Cloud's `_pipecatCloudServiceHost` (`agent.org`) plus org-scoped
    WebSocket query parameters so duplicate agent names across organizations route cleanly.
    """
    sep = "&" if "?" in ws_url else "?"
    full_ws_url = f"{ws_url}{sep}agent={agent_name}"
    if namespace:
        full_ws_url = f"{full_ws_url}&namespace={namespace}"
    if token:
        full_ws_url = f"{full_ws_url}&token={token}"
    service_host = f"{agent_name}.{namespace}" if namespace else agent_name
    xml_url = escape(full_ws_url, quote=True)
    xml_agent = escape(agent_name, quote=True)
    xml_service_host = escape(service_host, quote=True)
    # A carrier may drop the <Stream url> query string, so the single-use token is also sent as a
    # custom parameter; the gateway reads it from the start event (and strips it before the bot).
    xml_token_param = (
        f'<Parameter name="token" value="{escape(token, quote=True)}"/>' if token else ""
    )

    if provider == "twilio":
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response><Connect>"
            f'<Stream url="{xml_url}">'
            f'<Parameter name="_pipecatCloudServiceHost" value="{xml_service_host}"/>'
            f'<Parameter name="agent" value="{xml_agent}"/>'
            f"{xml_token_param}"
            "</Stream>"
            "</Connect></Response>"
        )
        return body, "application/xml"

    if provider == "telnyx":
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response><Connect>"
            f'<Stream url="{xml_url}" bidirectionalMode="rtp">'
            f'<Parameter name="_pipecatCloudServiceHost" value="{xml_service_host}"/>'
            f'<Parameter name="agent" value="{xml_agent}"/>'
            f"{xml_token_param}"
            "</Stream>"
            "</Connect></Response>"
        )
        return body, "application/xml"

    if provider == "plivo":
        extra_hdrs = f"_pipecatCloudServiceHost={xml_service_host},agent={xml_agent}"
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            '<Stream bidirectional="true" audioTrack="inbound" '
            f'contentType="audio/x-mulaw;rate=8000" extraHeaders="{extra_hdrs}">'
            f"{xml_url}</Stream>"
            "</Response>"
        )
        return body, "application/xml"

    if provider == "exotel":
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response><Connect>"
            f'<Stream url="{xml_url}">'
            f'<Parameter name="_pipecatCloudServiceHost" value="{xml_service_host}"/>'
            f'<Parameter name="agent" value="{xml_agent}"/>'
            f"{xml_token_param}"
            "</Stream>"
            "</Connect></Response>"
        )
        return body, "application/xml"

    if provider == "jambonz":
        meta: dict[str, Any] = {
            "_pipecatCloudServiceHost": service_host,
            "agent": agent_name,
        }
        if namespace:
            meta["namespace"] = namespace
        payload = [
            {
                "verb": "listen",
                "url": full_ws_url,
                "bidirectionalAudio": {
                    "enabled": True,
                    "streaming": True,
                    "sampleRate": 8000,
                },
                "metadata": meta,
            }
        ]
        return json.dumps(payload), "application/json"

    if provider == "vonage":
        hdrs: dict[str, Any] = {
            "_pipecatCloudServiceHost": service_host,
            "agent": agent_name,
        }
        if namespace:
            hdrs["namespace"] = namespace
        payload = [
            {
                "action": "connect",
                "endpoint": [
                    {
                        "type": "websocket",
                        "uri": full_ws_url,
                        "content-type": "audio/l16;rate=16000",
                        "headers": hdrs,
                    }
                ],
            }
        ]
        return json.dumps(payload), "application/json"

    # Genesys Cloud AudioHook WebSocket connection descriptor
    custom_params: dict[str, Any] = {
        "_pipecatCloudServiceHost": service_host,
        "agent": agent_name,
    }
    if namespace:
        custom_params["namespace"] = namespace
    out: dict[str, Any] = {
        "version": "2",
        "type": "audiohook",
        "provider": provider,
        "agent": agent_name,
        "serviceHost": service_host,
        "uri": full_ws_url,
        "websocketUrl": full_ws_url,
        "channel": "both",
        "media": [
            {
                "type": "audio",
                "format": "PCMU",
                "rate": 8000,
                "channels": ["external", "internal"],
            }
        ],
        "customParameters": custom_params,
    }
    if namespace:
        out["namespace"] = namespace
    return json.dumps(out), "application/json"


class TelephonyHandshakeDisconnected(Exception):
    """The carrier hung up before the handshake finished: there's no call to start."""


async def read_telephony_handshake(
    client_ws: WebSocket,
    provider: str,
    query_agent: str | None = None,
    query_namespace: str | None = None,
    timeout_seconds: float = 5.0,
    max_frames: int = 10,
    max_frame_bytes: int = 65536,
) -> tuple[str | None, dict[str, Any], list[str | bytes]]:
    """Buffer initial telephony frames so call_data is extracted even when query_agent is set."""
    buffered: list[str | bytes] = []
    default_call_data: dict[str, Any] = {"provider": provider, "namespace": query_namespace}
    frame_limit = min(max_frames, 3) if query_agent else max_frames
    wait_budget = min(timeout_seconds, 5.0) if query_agent else timeout_seconds

    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_budget
    while loop.time() < deadline:
        if len(buffered) >= frame_limit:
            if query_agent:
                return query_agent, default_call_data, buffered
            raise ValueError("Exceeded maximum telephony handshake frame count")
        remaining = max(0.05, deadline - loop.time())
        try:
            msg = await asyncio.wait_for(client_ws.receive(), timeout=remaining)
        except WebSocketDisconnect as exc:
            raise TelephonyHandshakeDisconnected() from exc
        except TimeoutError:
            if query_agent:
                return query_agent, default_call_data, buffered
            raise

        if msg.get("type") == "websocket.disconnect":
            # Claiming and activating a pod now would bill a call that is already gone.
            raise TelephonyHandshakeDisconnected()

        raw_bytes = msg.get("bytes")
        if raw_bytes is not None:
            if len(raw_bytes) > max_frame_bytes:
                raise ValueError("Telephony handshake frame exceeded maximum allowed size")
            buffered.append(raw_bytes)
            continue

        raw = msg.get("text")
        if raw is None:
            continue
        if len(raw.encode("utf-8")) > max_frame_bytes:
            raise ValueError("Telephony handshake frame exceeded maximum allowed size")
        buffered.append(raw)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            frame_agent, call_data = extract_agent_from_telephony_frame(provider, data)
            if query_namespace and not call_data.get("namespace"):
                call_data["namespace"] = query_namespace
            is_handshake = (
                data.get("event") in ("start", "websocket:connected")
                or data.get("type") in ("session:new", "open")
                or (provider == "vonage" and "content-type" in data)
            )
            resolved = query_agent or frame_agent
            if is_handshake or (not query_agent and frame_agent):
                merged = call_data if call_data else default_call_data
                return resolved, merged, buffered

    return query_agent, default_call_data, buffered


# Proxied calls open on this process; the preStop drain waits for this to reach zero.
ACTIVE_PROXIED_WEBSOCKETS = 0


@contextlib.contextmanager
def track_proxied_websocket() -> Iterator[None]:
    """Count an accepted client WebSocket for graceful preStop drain (OPS-1 / L-2)."""
    global ACTIVE_PROXIED_WEBSOCKETS
    ACTIVE_PROXIED_WEBSOCKETS += 1
    try:
        yield
    finally:
        ACTIVE_PROXIED_WEBSOCKETS -= 1


async def proxy_websocket_to_pod(
    client_ws: WebSocket,
    pod_ws_url: str,
    initial_frames: list[str | bytes] | None = None,
    pod_headers: dict[str, str] | None = None,
    *,
    count_active: bool = True,
) -> None:
    """Bidirectionally proxy text & binary WebSocket frames between client and agent pod."""
    if count_active:
        with track_proxied_websocket():
            await _proxy_websocket_to_pod(client_ws, pod_ws_url, initial_frames, pod_headers)
    else:
        await _proxy_websocket_to_pod(client_ws, pod_ws_url, initial_frames, pod_headers)


async def _proxy_websocket_to_pod(
    client_ws: WebSocket,
    pod_ws_url: str,
    initial_frames: list[str | bytes] | None,
    pod_headers: dict[str, str] | None,
) -> None:
    async with websockets.connect(
        pod_ws_url, max_size=16 * 1024 * 1024, additional_headers=pod_headers or None
    ) as pod_ws:
        for frame in initial_frames or []:
            await pod_ws.send(frame)

        async def client_to_pod() -> None:
            try:
                while True:
                    msg = await client_ws.receive()
                    msg_type = msg.get("type")
                    if msg_type == "websocket.disconnect":
                        break
                    if msg.get("text") is not None:
                        await pod_ws.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await pod_ws.send(msg["bytes"])
            except WebSocketDisconnect:
                pass
            finally:
                await pod_ws.close()

        async def pod_to_client() -> None:
            try:
                async for message in pod_ws:
                    if isinstance(message, str):
                        await client_ws.send_text(message)
                    else:
                        await client_ws.send_bytes(message)
            except websockets.ConnectionClosed:
                pass
            finally:
                with contextlib.suppress(Exception):
                    await client_ws.close()

        tasks = [
            asyncio.create_task(client_to_pod()),
            asyncio.create_task(pod_to_client()),
        ]
        done: set[asyncio.Task[None]] = set()
        pending: set[asyncio.Task[None]] = set(tasks)
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled() and task.exception():
                logger.debug("WS proxy task ended with: %s", task.exception())


def http_to_ws(url: str) -> str:
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    return url


async def prepare(start: SessionStart) -> None:
    """Mint the one-time ``/ws/session`` token (also carries telephony call data to the pod)."""
    settings = start.ctx.settings
    ws_token = mint_session_token(
        secret=settings.session_token_secret,
        session_id=start.session_id,
        agent_name=start.agent_name,
        namespace=start.namespace,
        ttl_seconds=120,
    )
    start.activate.wsToken = ws_token
    start.activate.telephonyProvider = start.telephony_provider
    start.activate.callData = start.call_data
    ws_base = http_to_ws(settings.gateway_public_url.rstrip("/"))
    start.response.wsToken = ws_token
    start.response.wsUrl = f"{ws_base}/ws/session/{start.session_id}?token={ws_token}"
