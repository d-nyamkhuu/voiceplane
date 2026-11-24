"""Example Twilio Media Streams & generic WebSocket Pipecat agent."""

from __future__ import annotations

import json
import logging

from pipecat_k8s_runner.types import RunnerArguments, WebSocketRunnerArguments

logger = logging.getLogger("example.websocket_twilio")


async def bot(runner_args: RunnerArguments) -> None:
    if not isinstance(runner_args, WebSocketRunnerArguments):
        raise ValueError("This example requires WebSocketRunnerArguments")

    ws = runner_args.websocket
    logger.info(
        "Twilio/WS call connected: session=%s provider=%s call_data=%s",
        runner_args.session_id,
        runner_args.transport_type,
        runner_args.call_data,
    )
    while not runner_args.cancel_event.is_set():
        msg = await ws.receive()
        if msg.get("type") == "websocket.disconnect":
            break
        if text := msg.get("text"):
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                frame = {"raw": text}
            if frame.get("event") == "stop":
                break
            await ws.send_text(json.dumps({"event": "ack", "received": frame.get("event", "text")}))
