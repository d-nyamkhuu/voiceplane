"""Signed outbound webhook event dispatcher (HMAC-SHA256) with delivery ledger."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Any

from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url

logger = logging.getLogger("voiceplane_gateway.webhooks")


def sign_webhook_payload(
    secret: str, raw_body: bytes, timestamp: int | None = None
) -> dict[str, str]:
    ts = str(timestamp if timestamp is not None else int(time.time()))
    sig = hmac.new(
        secret.encode("utf-8"), ts.encode("ascii") + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Voiceplane-Webhook-Timestamp": ts,
        "X-Voiceplane-Webhook-Signature": f"sha256={sig}",
    }


async def deliver_single_webhook(
    ctx: GatewayContext,
    webhook_id: str,
    url: str,
    secret: str,
    event_type: str,
    payload: dict[str, Any],
) -> tuple[bool, int | None, str | None]:
    envelope = {
        "event": event_type,
        "timestamp": int(time.time()),
        "data": payload,
    }
    raw = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    headers = sign_webhook_payload(secret, raw)
    status_code: int | None = None
    success = False
    err_msg: str | None = None

    try:
        await validate_outbound_url(
            url,
            allow_internal_hosts=ctx.settings.parsed_allowed_internal_hosts(),
        )
        async with safe_async_client(
            ctx.settings.parsed_allowed_internal_hosts(), timeout=8.0
        ) as client:
            resp = await client.post(url, content=raw, headers=headers)
            status_code = resp.status_code
            success = 200 <= resp.status_code < 300
            if not success:
                err_msg = f"HTTP {resp.status_code}"
    except SSRFBlockedError as exc:
        err_msg = f"Blocked by SSRF policy: {exc}"
        logger.warning("Blocked webhook SSRF attempt %s -> %s: %s", event_type, url, exc)
    except Exception as exc:
        err_msg = f"Delivery failed ({type(exc).__name__})"
        logger.debug("Webhook delivery %s -> %s failed: %s", event_type, url, exc)

    await ctx.sessions.record_webhook_delivery(
        webhook_id=webhook_id,
        event_type=event_type,
        status_code=status_code,
        success=success,
        error=err_msg,
    )
    return success, status_code, err_msg


async def emit_event(
    ctx: GatewayContext,
    event_type: str,
    payload: dict[str, Any],
    namespace: str = "*",
) -> None:
    """Fan out a signed webhook event asynchronously to all subscribed active webhooks."""
    hooks = await ctx.sessions.list_matching_webhooks(event_type=event_type, namespace=namespace)
    if not hooks:
        return
    for hook in hooks:
        asyncio.create_task(
            deliver_single_webhook(
                ctx=ctx,
                webhook_id=hook.id,
                url=hook.url,
                secret=hook.secret,
                event_type=event_type,
                payload=payload,
            ),
            name=f"webhook-{hook.id[:8]}-{event_type}",
        )
