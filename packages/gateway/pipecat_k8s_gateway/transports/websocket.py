"""Session-aware WebSocket reverse proxy and telephony Media Streams handshake parser."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

import websockets
from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger("pipecat_k8s_gateway.transports.ws")


def extract_agent_from_telephony_frame(
    provider: str, payload: dict[str, Any]
) -> tuple[str | None, dict[str, Any]]:
    """Parse initial telephony handshake frame to determine target Pipecat agent name.

    Supports Pipecat Cloud's `_pipecatCloudServiceHost` parameter (`agent.org` -> `agent`)
    as well as explicit `agent` / `agentName` custom parameters.
    """
    event = payload.get("event")
    if event != "start":
        return None, {}

    start_obj = payload.get("start") or {}
    custom = start_obj.get("customParameters") or payload.get("customParameters") or {}

    service_host = custom.get("_pipecatCloudServiceHost") or custom.get("serviceHost")
    agent_name = custom.get("agent") or custom.get("agentName")
    if not agent_name and isinstance(service_host, str) and service_host:
        agent_name = service_host.split(".", 1)[0]

    call_data = {
        "provider": provider,
        "streamSid": payload.get("streamSid") or start_obj.get("streamSid"),
        "callSid": start_obj.get("callSid"),
        "customParameters": custom,
    }
    return agent_name, call_data


async def read_telephony_handshake(
    client_ws: WebSocket,
    provider: str,
    query_agent: str | None = None,
    timeout_seconds: float = 10.0,
    max_frames: int = 10,
    max_frame_bytes: int = 65536,
) -> tuple[str | None, dict[str, Any], list[str]]:
    """Buffer initial telephony JSON events until `start` arrives (or agent is resolved)."""
    buffered: list[str] = []
    if query_agent:
        return query_agent, {"provider": provider}, buffered

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        if len(buffered) >= max_frames:
            raise ValueError("Exceeded maximum telephony handshake frame count")
        remaining = max(0.1, deadline - asyncio.get_running_loop().time())
        raw = await asyncio.wait_for(client_ws.receive_text(), timeout=remaining)
        if len(raw.encode("utf-8")) > max_frame_bytes:
            raise ValueError("Telephony handshake frame exceeded maximum allowed size")
        buffered.append(raw)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            agent_name, call_data = extract_agent_from_telephony_frame(provider, data)
            if agent_name or data.get("event") == "start":
                return agent_name, call_data, buffered

    return None, {"provider": provider}, buffered


async def proxy_websocket_to_pod(
    client_ws: WebSocket,
    pod_ws_url: str,
    initial_frames: list[str] | None = None,
) -> None:
    """Bidirectionally proxy text & binary WebSocket frames between client and agent pod."""
    async with websockets.connect(pod_ws_url, max_size=16 * 1024 * 1024) as pod_ws:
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
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled() and task.exception():
                logger.debug("WS proxy task ended with: %s", task.exception())
