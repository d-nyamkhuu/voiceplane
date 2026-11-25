"""Signed outbound webhook event dispatcher (HMAC-SHA256) with durable DB queue."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import WebhookDeliveryRow, WebhookRow
from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url

logger = logging.getLogger("voiceplane_gateway.webhooks")

# Backoff schedule for synchronous deliver_single_webhook() calls.
_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (1.0, 3.0)
# Exponential backoff schedule for the durable DB-backed retry worker (seconds between attempts).
_DURABLE_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 10.0, 30.0, 120.0)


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


def _is_retryable_status(status_code: int | None) -> bool:
    """Network failures, 408, 429, and 5xx responses are retryable; other 4xx are permanent."""
    if status_code is None:
        return True
    return status_code in (408, 429) or status_code >= 500


async def attempt_webhook_post(
    ctx: GatewayContext,
    url: str,
    secret: str,
    event_type: str,
    payload: dict[str, Any],
) -> tuple[bool, int | None, str | None, bool]:
    """Perform one signed HTTP POST attempt.

    Returns ``(success, status_code, error_message, retryable)``.
    """
    envelope = {
        "event": event_type,
        "timestamp": int(time.time()),
        "data": payload,
    }
    raw = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")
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
        return False, None, err_msg, False
    except Exception as exc:
        err_msg = f"Delivery failed ({type(exc).__name__})"
        logger.debug("Webhook delivery %s -> %s failed: %s", event_type, url, exc)

    retryable = (not success) and _is_retryable_status(status_code)
    return success, status_code, err_msg, retryable


async def deliver_single_webhook(
    ctx: GatewayContext,
    webhook_id: str,
    url: str,
    secret: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    max_attempts: int = 3,
) -> tuple[bool, int | None, str | None]:
    """Synchronously deliver a single webhook (used for ``POST /v1/webhooks/{id}/test``)."""
    payload_str = json.dumps(payload, separators=(",", ":"), default=str)
    total_attempts = max(1, max_attempts)
    success = False
    status_code: int | None = None
    err_msg: str | None = None
    delivery_id: str | None = None

    for attempt in range(1, total_attempts + 1):
        success, status_code, err_msg, retryable = await attempt_webhook_post(
            ctx, url, secret, event_type, payload
        )
        will_retry = retryable and attempt < total_attempts
        delay = (
            _RETRY_BACKOFF_SECONDS[min(attempt - 1, len(_RETRY_BACKOFF_SECONDS) - 1)]
            if will_retry
            else 0.0
        )
        # Keep next_retry_at=None while retrying synchronously in-process so run_webhook_worker
        # never claims and double-delivers the same row concurrently.
        next_retry = None

        if delivery_id is None:
            recorded = await ctx.sessions.record_webhook_delivery(
                webhook_id=webhook_id,
                event_type=event_type,
                status_code=status_code,
                success=success,
                error=err_msg,
                attempts=attempt,
                payload_json=payload_str,
                next_retry_at=next_retry,
            )
            delivery_id = recorded.id
        else:
            await ctx.sessions.update_webhook_delivery(
                delivery_id,
                status_code=status_code,
                success=success,
                error=err_msg,
                attempts=attempt,
                next_retry_at=next_retry,
            )

        if not will_retry:
            break
        await asyncio.sleep(delay)

    return success, status_code, err_msg


def _parse_stored_payload(payload_json: str | None) -> dict[str, Any]:
    if not payload_json:
        return {}
    try:
        parsed = json.loads(payload_json)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {}


async def _execute_claimed_delivery(
    ctx: GatewayContext,
    delivery: WebhookDeliveryRow,
    hook: WebhookRow | None,
    *,
    max_attempts: int,
) -> None:
    new_attempts = (delivery.attempts or 0) + 1
    if hook is None or not hook.is_active:
        await ctx.sessions.update_webhook_delivery(
            delivery.id,
            status_code=delivery.status_code,
            success=False,
            error="Webhook disabled or deleted",
            attempts=delivery.attempts or 0,
            next_retry_at=None,
        )
        return

    payload = _parse_stored_payload(delivery.payload_json)
    success, status_code, err_msg, retryable = await attempt_webhook_post(
        ctx=ctx,
        url=hook.url,
        secret=hook.secret,
        event_type=delivery.event_type,
        payload=payload,
    )
    will_retry = retryable and new_attempts < max_attempts
    if will_retry:
        delay = _DURABLE_RETRY_BACKOFF_SECONDS[
            min(new_attempts - 1, len(_DURABLE_RETRY_BACKOFF_SECONDS) - 1)
        ]
        next_retry: datetime | None = datetime.now(UTC) + timedelta(seconds=delay)
    else:
        next_retry = None

    await ctx.sessions.update_webhook_delivery(
        delivery.id,
        status_code=status_code,
        success=success,
        error=err_msg,
        attempts=new_attempts,
        next_retry_at=next_retry,
    )


async def process_due_webhook_deliveries(
    ctx: GatewayContext,
    *,
    batch_size: int | None = None,
    lease_seconds: int | None = None,
    max_attempts: int | None = None,
) -> int:
    """Atomically claim and execute one batch of due durable webhook deliveries.

    Uses PostgreSQL ``FOR UPDATE SKIP LOCKED`` (and atomic conditional lease updates on SQLite)
    so multiple Gateway replicas never double-deliver, while crashed pods' leases expire and
    are automatically retried by surviving replicas.
    """
    cfg = ctx.settings
    limit = batch_size if batch_size is not None else cfg.webhook_batch_size
    lease = lease_seconds if lease_seconds is not None else cfg.webhook_lease_seconds
    attempts_cap = max_attempts if max_attempts is not None else cfg.webhook_max_attempts

    claimed = await ctx.sessions.claim_due_webhook_deliveries(
        limit=limit,
        lease_seconds=lease,
    )
    if not claimed:
        return 0

    results = await asyncio.gather(
        *(
            _execute_claimed_delivery(ctx, delivery, hook, max_attempts=attempts_cap)
            for delivery, hook in claimed
        ),
        return_exceptions=True,
    )
    for (delivery, _hook), res in zip(claimed, results, strict=True):
        if isinstance(res, Exception):
            logger.warning(
                "Unexpected error executing webhook delivery %s: %s",
                delivery.id,
                res,
                exc_info=res,
            )
    return len(claimed)


async def run_webhook_worker(ctx: GatewayContext) -> None:
    """Background loop that drains durable webhook deliveries from the database."""
    poll_interval = max(0.05, ctx.settings.webhook_poll_interval_seconds)
    batch_size = ctx.settings.webhook_batch_size
    while True:
        ctx.webhook_wakeup.clear()
        try:
            processed = await process_due_webhook_deliveries(ctx)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Durable webhook worker poll failed", exc_info=True)
            await asyncio.sleep(poll_interval)
            continue

        if processed >= batch_size:
            # Backlog present: drain the next batch immediately without waiting.
            continue

        with suppress(TimeoutError):
            await asyncio.wait_for(ctx.webhook_wakeup.wait(), timeout=poll_interval)


async def emit_event(
    ctx: GatewayContext,
    event_type: str,
    payload: dict[str, Any],
    namespace: str = "*",
) -> list[str]:
    """Durably enqueue a signed webhook event for matching active webhooks and wake the worker."""
    hooks = await ctx.sessions.list_matching_webhooks(event_type=event_type, namespace=namespace)
    if not hooks:
        return []
    payload_str = json.dumps(payload, separators=(",", ":"), default=str)
    delivery_ids = await ctx.sessions.enqueue_webhook_deliveries(
        [(hook.id, event_type, payload_str) for hook in hooks]
    )
    ctx.webhook_wakeup.set()
    return delivery_ids
