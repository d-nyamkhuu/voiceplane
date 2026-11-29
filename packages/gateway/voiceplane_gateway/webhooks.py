"""Signed outbound webhook event dispatcher (HMAC-SHA256) with durable DB queue."""

from __future__ import annotations

import asyncio
import contextvars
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
# An attempt is abandoned this long before its lease ends, so it never outlives the lease.
_LEASE_SAFETY_MARGIN_SECONDS = 5.0

DELIVERY_ID_HEADER = "X-Voiceplane-Delivery-Id"
# The durable delivery being attempted, sent as X-Voiceplane-Delivery-Id so receivers can
# drop the duplicates that at-least-once delivery implies (ERR-7). A context variable keeps
# attempt_webhook_post's signature unchanged for existing callers.
_current_delivery_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "voiceplane_webhook_delivery_id", default=None
)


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
    delivery_id = _current_delivery_id.get()
    if delivery_id:
        headers[DELIVERY_ID_HEADER] = delivery_id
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
    lease_seconds: float | None = None,
) -> None:
    """Attempt one claimed delivery and record the outcome under its lease (ERR-7).

    The claim already counted this attempt in SQL (``attempts = attempts + 1``) and stamped
    ``lease_token``; the outcome is written only while that token is still current, so a
    worker that outlived its lease cannot overwrite the replica that re-claimed the row.
    """
    attempts = delivery.attempts or 0
    token = delivery.lease_token

    async def finish(**kwargs: Any) -> None:
        if not await ctx.sessions.finish_webhook_delivery(delivery.id, token, **kwargs):
            logger.warning(
                "Webhook delivery %s lost its lease before the outcome was recorded; "
                "another replica owns it now",
                delivery.id,
            )

    if hook is None or not hook.is_active:
        await finish(
            status_code=delivery.status_code,
            success=False,
            error="Webhook disabled or deleted",
            next_retry_at=None,
            refund_attempt=True,
        )
        return
    if attempts > max_attempts:
        # A previous holder died mid-attempt after the last allowed try.
        await finish(
            status_code=delivery.status_code,
            success=False,
            error=delivery.error or "Maximum delivery attempts reached",
            next_retry_at=None,
            refund_attempt=True,
        )
        return

    payload = _parse_stored_payload(delivery.payload_json)
    lease = lease_seconds if lease_seconds is not None else ctx.settings.webhook_lease_seconds
    remaining_lease = float(lease)
    if delivery.next_retry_at is not None:
        lease_until = (
            delivery.next_retry_at
            if delivery.next_retry_at.tzinfo is not None
            else delivery.next_retry_at.replace(tzinfo=UTC)
        )
        remaining_lease = min(remaining_lease, (lease_until - datetime.now(UTC)).total_seconds())
    reset = _current_delivery_id.set(delivery.id)
    try:
        if remaining_lease <= 0:
            success, status_code, err_msg, retryable = (
                False,
                None,
                "Lease expired before delivery attempt",
                True,
            )
        else:
            budget = min(
                remaining_lease,
                max(1.0, remaining_lease - _LEASE_SAFETY_MARGIN_SECONDS),
            )
            try:
                success, status_code, err_msg, retryable = await asyncio.wait_for(
                    attempt_webhook_post(
                        ctx=ctx,
                        url=hook.url,
                        secret=hook.secret,
                        event_type=delivery.event_type,
                        payload=payload,
                    ),
                    timeout=budget,
                )
            except TimeoutError:
                success, status_code, err_msg, retryable = (
                    False,
                    None,
                    "Delivery timed out",
                    True,
                )
    finally:
        _current_delivery_id.reset(reset)
    will_retry = retryable and attempts < max_attempts
    if will_retry:
        delay = _DURABLE_RETRY_BACKOFF_SECONDS[
            min(max(attempts, 1) - 1, len(_DURABLE_RETRY_BACKOFF_SECONDS) - 1)
        ]
        next_retry: datetime | None = datetime.now(UTC) + timedelta(seconds=delay)
    else:
        next_retry = None

    await finish(
        status_code=status_code,
        success=success,
        error=err_msg,
        next_retry_at=next_retry,
    )


async def process_due_webhook_deliveries(
    ctx: GatewayContext,
    *,
    batch_size: int | None = None,
    lease_seconds: int | None = None,
    max_attempts: int | None = None,
) -> int:
    """Atomically claim and execute one batch of due durable webhook deliveries, then return.

    Uses PostgreSQL ``FOR UPDATE SKIP LOCKED`` (and atomic conditional lease updates on SQLite)
    so multiple Gateway replicas never double-deliver, while crashed pods' leases expire and
    are automatically retried by surviving replicas. The background worker uses
    :class:`WebhookDispatcher` instead (no batch barrier); this one-shot drain is kept for
    callers that want to wait for a batch.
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
            _execute_claimed_delivery(
                ctx, delivery, hook, max_attempts=attempts_cap, lease_seconds=lease
            )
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


class WebhookDispatcher:
    """Keeps up to ``concurrency`` deliveries in flight, at most ``per_endpoint`` per webhook
    (GW-6).

    Each delivery runs as its own task and frees its slot the moment it finishes, so one slow
    endpoint no longer holds back a whole batch (no ``gather`` barrier). Only as many rows as
    there are free slots are claimed, so no claimed row waits in memory while its lease runs
    out. Endpoints already at their cap are excluded from the claim; rows of a webhook
    beyond its remaining cap within one claim are handed straight back.
    """

    def __init__(self, ctx: GatewayContext) -> None:
        cfg = ctx.settings
        self.ctx = ctx
        self.concurrency = max(1, int(cfg.webhook_concurrency))
        self.per_endpoint = max(1, int(cfg.webhook_per_endpoint_concurrency))
        self.batch_size = max(1, int(cfg.webhook_batch_size))
        self.lease_seconds = cfg.webhook_lease_seconds
        self.max_attempts = cfg.webhook_max_attempts
        self.tasks: set[asyncio.Task[None]] = set()
        self.in_flight: dict[str, int] = {}
        self.slot_freed = asyncio.Event()

    @property
    def free_slots(self) -> int:
        return self.concurrency - len(self.tasks)

    async def fill(self) -> tuple[bool, bool]:
        """Claim and start deliveries for the free slots.

        Returns ``(more, slot_bound)``: ``more`` means the claim filled everything asked for,
        so more due rows are probably waiting; ``slot_bound`` means a finishing delivery
        (pool full, or an endpoint at its cap) is the event that can unblock further claims.
        """
        want = min(self.free_slots, self.batch_size)
        if want <= 0:
            return False, True
        busy = [wid for wid, n in self.in_flight.items() if n >= self.per_endpoint]
        claimed = await self.ctx.sessions.claim_due_webhook_deliveries(
            limit=want,
            lease_seconds=self.lease_seconds,
            exclude_webhook_ids=busy or None,
        )
        for delivery, hook in claimed:
            wid = delivery.webhook_id
            if self.in_flight.get(wid, 0) >= self.per_endpoint and delivery.lease_token:
                await self.ctx.sessions.release_webhook_delivery(delivery.id, delivery.lease_token)
                continue
            self.in_flight[wid] = self.in_flight.get(wid, 0) + 1
            task = asyncio.create_task(
                _execute_claimed_delivery(
                    self.ctx,
                    delivery,
                    hook,
                    max_attempts=self.max_attempts,
                    lease_seconds=self.lease_seconds,
                ),
                name=f"voiceplane-webhook-delivery-{delivery.id}",
            )
            self.tasks.add(task)
            task.add_done_callback(lambda t, w=wid, d=delivery.id: self._done(t, w, d))
        more = len(claimed) >= want
        return more, more or bool(busy) or self.free_slots <= 0

    def _done(self, task: asyncio.Task[None], webhook_id: str, delivery_id: str) -> None:
        self.tasks.discard(task)
        left = self.in_flight.get(webhook_id, 1) - 1
        if left > 0:
            self.in_flight[webhook_id] = left
        else:
            self.in_flight.pop(webhook_id, None)
        self.slot_freed.set()
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "Unexpected error executing webhook delivery %s",
                delivery_id,
                exc_info=task.exception(),
            )

    async def shutdown(self) -> None:
        """Cancel in-flight deliveries and wait for them; their leases expire and another
        replica (or the next boot) retries them."""
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


async def run_webhook_worker(ctx: GatewayContext) -> None:
    """Background loop that drains durable webhook deliveries through a concurrency pool."""
    poll_interval = max(0.05, ctx.settings.webhook_poll_interval_seconds)
    dispatcher = WebhookDispatcher(ctx)
    try:
        while True:
            ctx.webhook_wakeup.clear()
            dispatcher.slot_freed.clear()
            try:
                more, slot_bound = await dispatcher.fill()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Durable webhook worker poll failed", exc_info=True)
                await asyncio.sleep(poll_interval)
                continue

            if more and dispatcher.free_slots > 0:
                # Backlog present and capacity left: claim the next rows immediately.
                continue
            waiters = [asyncio.ensure_future(ctx.webhook_wakeup.wait())]
            if slot_bound:
                # Capacity-bound: a finishing delivery is the signal to claim more.
                waiters.append(asyncio.ensure_future(dispatcher.slot_freed.wait()))
            try:
                await asyncio.wait(
                    waiters, timeout=poll_interval, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for w in waiters:
                    w.cancel()
                    with suppress(asyncio.CancelledError):
                        await w
    finally:
        await dispatcher.shutdown()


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
