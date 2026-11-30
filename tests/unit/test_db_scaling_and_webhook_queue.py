"""Gateway database layer at scale, and the durable webhook queue.

Usage rollup, webhook namespace filter, single-statement timeline inserts, batched retention,
audit namespaces / keyset / streaming export, SCIM scope in SQL, stats cache, keyset lists,
webhook lease fencing, webhook concurrency pool, pool settings, plus ``list_sessions`` search /
keyset.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, func, select, text, update
from voiceplane_common.models import SessionEventInput
from voiceplane_gateway import webhooks as webhooks_mod
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import (
    AuditLogRow,
    OrgUsageMonthlyRow,
    SessionStore,
    WebhookDeliveryRow,
    decode_cursor,
    encode_cursor,
)
from voiceplane_gateway.main import (
    run_retention_sweep_once,
)
from voiceplane_gateway.webhooks import WebhookDispatcher, run_webhook_worker

NS = "team-a"


async def _store(url: str) -> SessionStore:
    store = SessionStore(url, stats_cache_seconds=0)
    await store.init_db()
    return store


@contextmanager
def _statements(store: SessionStore) -> Iterator[list[str]]:
    seen: list[str] = []

    def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(" ".join(statement.split()).lower())

    event.listen(store.engine.sync_engine, "before_cursor_execute", capture)
    try:
        yield seen
    finally:
        event.remove(store.engine.sync_engine, "before_cursor_execute", capture)


async def _session(store: SessionStore, sid: str, ns: str = NS, agent: str = "bot") -> None:
    await store.create_session(sid, agent, ns, f"pod-{sid}", "rev1", "livekit")


def _runner_ev(seq: int, offset: int, *, ts: datetime | None = None) -> SessionEventInput:
    return SessionEventInput(
        seq=seq,
        timestamp=ts or datetime(2026, 11, 27, 10, 0, 0, offset, tzinfo=UTC),
        offsetMs=offset,
        category="transcript",
        eventType="bot.transcript",
        title=f"runner-{seq}",
    )


# ---------- timeline ingestion ----------


async def test_timeline_batch_is_one_insert_and_keeps_seq_semantics(db_url: str) -> None:
    store = await _store(db_url)
    try:
        await _session(store, "s1")
        # A gateway-side event (DTMF) takes the next number, seq 1, before the runner's batch.
        gw = SessionEventInput(offsetMs=5, category="dtmf", eventType="dtmf.sent", title="dtmf")
        assert await store.append_session_events("s1", [gw]) == 1

        with _statements(store) as seen:
            assert await store.append_session_events("s1", [_runner_ev(2, 20)]) == 1
        stmts = [s for s in seen if s.startswith(("select", "insert"))]
        # Fast path: one index MAX(seq) lookup and one INSERT … ON CONFLICT DO NOTHING.
        assert len(stmts) == 2, stmts
        assert "max(session_events.seq)" in stmts[0]
        assert stmts[1].startswith("insert into session_events") and "on conflict" in stmts[1]
        assert not any("count(" in s for s in seen)

        # The runner's seq 1 collides with the gateway's DTMF row: a new event, so renumbered.
        batch = [_runner_ev(1, 10), _runner_ev(3, 30)]
        assert await store.append_session_events("s1", batch) == 2
        # At-least-once resend (also of the renumbered event): stored once.
        assert await store.append_session_events("s1", batch) == 0
        assert await store.append_session_events("s1", [_runner_ev(2, 20)]) == 0

        timeline = await store.get_session_timeline("s1")
        assert timeline is not None
        titles = [e.title for e in timeline.events]
        assert sorted(t for t in titles if t.startswith("runner-")) == [
            "runner-1",
            "runner-2",
            "runner-3",
        ]
        assert titles.count("dtmf") == 1
        seqs = [e.seq for e in timeline.events]
        assert len(seqs) == len(set(seqs))
    finally:
        await store.close()


async def test_timeline_cap_bounds_rows_by_seq(db_url: str) -> None:
    store = await _store(db_url)
    try:
        await _session(store, "s1")
        events = [_runner_ev(i, i) for i in range(1, 9)]
        assert await store.append_session_events("s1", events, max_events_per_session=5) == 4
        no_seq = [SessionEventInput(offsetMs=99, category="lifecycle", eventType="x", title="x")]
        assert await store.append_session_events("s1", no_seq, max_events_per_session=5) == 0
        async with store.session_factory() as db:
            n = (await db.execute(text("SELECT COUNT(*) FROM session_events"))).scalar_one()
        assert n == 5  # session.started (seq 0) + seq 1..4
    finally:
        await store.close()


# ---------- monthly usage rollup ----------


async def _complete_with_duration(store: SessionStore, sid: str, seconds: int) -> None:
    async with store.session_factory() as db:
        await db.execute(
            update(type_session())
            .where(type_session().session_id == sid)
            .values(started_at=datetime.now(UTC) - timedelta(seconds=seconds))
        )
        await db.commit()
    # complete_session computes the duration from started_at; keep it inside this month.
    await store.complete_session(sid, status="completed")


def type_session() -> Any:
    from voiceplane_gateway.db import SessionRow

    return SessionRow


async def test_org_usage_reads_rollup_not_month_aggregate(db_url: str) -> None:
    store = await _store(db_url)
    try:
        now = datetime.now(UTC)
        if now.day == 1 and now.hour == 0 and now.minute < 5:
            pytest.skip("too close to a month boundary")
        await _session(store, "s1")
        first = await store.compute_org_usage(NS)  # seeds the row from sessions
        assert (first.activeSessions, first.monthlySessions) == (1, 1)

        await _session(store, "s2")
        await _session(store, "s3")
        await _complete_with_duration(store, "s1", 120)
        assert await store.delete_session("s3")

        with _statements(store) as seen:
            usage = await store.compute_org_usage(NS, agent_count=4)
        assert usage.activeSessions == 1
        assert usage.monthlySessions == 2
        assert usage.agentCount == 4
        assert 2.0 <= usage.monthlyMinutes <= 2.2  # s1's 120 s plus a moment of live s2
        # No whole-month COUNT/SUM over sessions on the read path.
        assert not any("sum(" in s and "from sessions" in s for s in seen), seen

        # Drift (a pod of the previous release did not maintain the row) heals on reconcile.
        async with store.session_factory() as db:
            await db.execute(update(OrgUsageMonthlyRow).values(session_count=99, settled_ms=0))
            await db.commit()
        assert (await store.compute_org_usage(NS)).monthlySessions == 99
        assert await store.reconcile_org_usage() >= 1
        healed = await store.compute_org_usage(NS)
        assert healed.monthlySessions == 2 and healed.monthlyMinutes >= 2.0

        many = await store.compute_org_usage_many([NS, "team-empty"])
        assert many["team-empty"].monthlySessions == 0
        assert many[NS].monthlySessions == 2
    finally:
        await store.close()


# ---------- webhook namespace filter ----------


async def test_matching_webhooks_filter_namespace_in_sql(db_url: str) -> None:
    store = await _store(db_url)
    try:
        a = await store.create_webhook("a", "https://h.example/a", ["session.started"], NS)
        await store.create_webhook("b", "https://h.example/b", ["*"], "team-b")
        star = await store.create_webhook("all", "https://h.example/all", ["*"], "*")
        await store.create_webhook("other-ev", "https://h.example/x", ["agent.created"], NS)
        with _statements(store) as seen:
            hooks = await store.list_matching_webhooks("session.started", NS)
        assert {h.id for h in hooks} == {a.id, star.id}
        assert any("webhooks.namespace in" in s for s in seen)
        assert {h.id for h in await store.list_matching_webhooks("session.started", "*")} == {
            star.id
        }
    finally:
        await store.close()


# ---------- lease fencing, attempts in SQL, manual re-queue ----------


async def test_webhook_lease_is_fenced_and_attempts_count_in_sql(db_url: str) -> None:
    store = await _store(db_url)
    try:
        hook = await store.create_webhook("h", "https://h.example/x", ["*"], NS)
        t0 = datetime.now(UTC)
        (did,) = await store.enqueue_webhook_deliveries([(hook.id, "e", "{}")], now=t0)

        ((first, _),) = await store.claim_due_webhook_deliveries(lease_seconds=30, now=t0)
        assert first.attempts == 1 and first.lease_token
        # Worker A stalls past its lease; replica B re-claims with a new token.
        ((second, _),) = await store.claim_due_webhook_deliveries(
            lease_seconds=30, now=t0 + timedelta(seconds=31)
        )
        assert second.attempts == 2 and second.lease_token != first.lease_token

        assert await store.finish_webhook_delivery(
            did, second.lease_token, status_code=200, success=True, error=None, next_retry_at=None
        )
        # A's late failure can no longer flip B's success back.
        assert not await store.finish_webhook_delivery(
            did, first.lease_token, status_code=500, success=False, error="x", next_retry_at=t0
        )
        row = await store.get_webhook_delivery(did)
        assert row is not None and row.success and row.attempts == 2 and row.lease_token is None

        status, _ = await store.requeue_webhook_delivery(did, hook.id, max_attempts=5)
        assert status == "delivered"
        assert (await store.requeue_webhook_delivery("nope", hook.id, max_attempts=5))[0] == (
            "not_found"
        )
    finally:
        await store.close()


async def test_manual_retry_requeues_instead_of_posting(db_url: str) -> None:
    store = await _store(db_url)
    try:
        hook = await store.create_webhook("h", "https://h.example/x", ["*"], NS)
        t0 = datetime.now(UTC)
        (did,) = await store.enqueue_webhook_deliveries([(hook.id, "e", "{}")], now=t0)
        ((claimed, _),) = await store.claim_due_webhook_deliveries(lease_seconds=60, now=t0)
        # While a worker holds a live lease the row is not re-queued (no double send).
        assert (await store.requeue_webhook_delivery(did, hook.id, max_attempts=3))[0] == (
            "in_flight"
        )
        await store.finish_webhook_delivery(
            did, claimed.lease_token, status_code=503, success=False, error="x", next_retry_at=None
        )
        async with store.session_factory() as db:  # exhausted budget
            await db.execute(update(WebhookDeliveryRow).values(attempts=7))
            await db.commit()
        status, row = await store.requeue_webhook_delivery(did, hook.id, max_attempts=3)
        assert status == "queued" and row is not None
        assert row.attempts == 2 and row.success is False  # one attempt left in the budget
        assert len(await store.claim_due_webhook_deliveries(lease_seconds=60)) == 1
    finally:
        await store.close()


class _FakeResp:
    status_code = 200


class _FakeClient:
    def __init__(self, sent: list[dict[str, str]]) -> None:
        self.sent = sent

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def post(self, _url: str, *, content: bytes, headers: dict[str, str]) -> _FakeResp:
        self.sent.append(headers)
        return _FakeResp()


def _ctx(store: SessionStore, **settings: Any) -> Any:
    return SimpleNamespace(
        settings=GatewaySettings(auth_mode="optional", **settings),
        sessions=store,
        webhook_wakeup=asyncio.Event(),
        recordings=None,
    )


async def test_delivery_id_header_is_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = await _store(f"sqlite+aiosqlite:///{tmp_path / 'w.db'}")
    sent: list[dict[str, str]] = []

    async def allow(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(webhooks_mod, "validate_outbound_url", allow)
    monkeypatch.setattr(webhooks_mod, "safe_async_client", lambda *_a, **_k: _FakeClient(sent))
    try:
        hook = await store.create_webhook("h", "https://h.example/x", ["*"], NS)
        (did,) = await store.enqueue_webhook_deliveries([(hook.id, "e", "{}")])
        assert await webhooks_mod.process_due_webhook_deliveries(_ctx(store)) == 1
        assert sent and sent[0][webhooks_mod.DELIVERY_ID_HEADER] == did
        row = await store.get_webhook_delivery(did)
        assert row is not None and row.success and row.attempts == 1
        # The test endpoint path (no durable row) sends no delivery id.
        await webhooks_mod.attempt_webhook_post(_ctx(store), "https://h.example/x", "s", "e", {})
        assert webhooks_mod.DELIVERY_ID_HEADER not in sent[-1]
    finally:
        await store.close()


# ---------- concurrency pool, per-endpoint cap ----------


async def test_slow_endpoint_does_not_block_others_and_is_capped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await _store(f"sqlite+aiosqlite:///{tmp_path / 'w.db'}")
    release = asyncio.Event()
    in_flight: dict[str, int] = {}
    peak: dict[str, int] = {}

    async def fake_post(
        ctx: Any, url: str, secret: str, event_type: str, payload: Any
    ) -> tuple[bool, int, None, bool]:
        in_flight[url] = in_flight.get(url, 0) + 1
        peak[url] = max(peak.get(url, 0), in_flight[url])
        try:
            if url.endswith("/slow"):
                await release.wait()
            return True, 200, None, False
        finally:
            in_flight[url] -= 1

    monkeypatch.setattr(webhooks_mod, "attempt_webhook_post", fake_post)
    ctx = _ctx(
        store,
        webhook_concurrency=8,
        webhook_per_endpoint_concurrency=2,
        webhook_batch_size=4,
        webhook_poll_interval_seconds=0.05,
    )
    worker: asyncio.Task[None] | None = None
    try:
        slow = await store.create_webhook("slow", "https://h.example/slow", ["*"], NS)
        fast = await store.create_webhook("fast", "https://h.example/fast", ["*"], NS)
        await store.enqueue_webhook_deliveries([(slow.id, "e", "{}") for _ in range(6)])
        fast_ids = await store.enqueue_webhook_deliveries([(fast.id, "e", "{}") for _ in range(6)])
        worker = asyncio.create_task(run_webhook_worker(ctx))

        async def fast_done() -> bool:
            rows = [await store.get_webhook_delivery(d) for d in fast_ids]
            return all(r is not None and r.success for r in rows)

        for _ in range(200):
            if await fast_done():
                break
            await asyncio.sleep(0.02)
        # Every fast delivery finished while the slow endpoint was still stuck.
        assert await fast_done()
        assert not release.is_set()
        assert peak["https://h.example/slow"] == 2  # per-endpoint cap
        release.set()
        for _ in range(200):
            async with store.session_factory() as db:
                left = (
                    await db.execute(
                        select(func.count()).where(WebhookDeliveryRow.success.is_(False))
                    )
                ).scalar_one()
            if left == 0:
                break
            await asyncio.sleep(0.02)
        assert left == 0
        assert peak["https://h.example/slow"] <= 2
    finally:
        release.set()
        if worker is not None:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        await store.close()


async def test_dispatcher_hands_back_rows_beyond_an_endpoint_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keep the one started delivery in flight until shutdown; a real attempt can fail fast
    # and leave ``tasks`` while ``fill`` is still handing back the other rows.
    async def _hold(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(webhooks_mod, "_execute_claimed_delivery", _hold)
    store = await _store(f"sqlite+aiosqlite:///{tmp_path / 'w.db'}")
    try:
        hook = await store.create_webhook("h", "https://h.example/x", ["*"], NS)
        await store.enqueue_webhook_deliveries([(hook.id, "e", "{}") for _ in range(5)])
        dispatcher = WebhookDispatcher(
            _ctx(
                store,
                webhook_concurrency=8,
                webhook_per_endpoint_concurrency=1,
                webhook_batch_size=5,
            )
        )
        dispatcher.in_flight[hook.id] = 0
        more, _slot_bound = await dispatcher.fill()
        assert len(dispatcher.tasks) == 1
        await dispatcher.shutdown()
        async with store.session_factory() as db:
            rows = (await db.execute(select(WebhookDeliveryRow))).scalars().all()
        released = [r for r in rows if r.lease_token is None and r.attempts == 0]
        assert len(released) == 4  # handed back without counting an attempt
        assert more  # the claim filled its batch, so the loop claims again right away
    finally:
        await store.close()


# ---------- batched retention, objects before rows ----------


class _FlakyStorage:
    def __init__(self, failing: set[str]) -> None:
        self.failing = failing
        self.deleted: list[str] = []

    async def delete(self, uri: str) -> bool:
        if uri in self.failing:
            raise RuntimeError("object store down")
        self.deleted.append(uri)
        return True


async def test_retention_deletes_in_batches_and_objects_before_rows(db_url: str) -> None:
    store = await _store(db_url)
    try:
        old = datetime.now(UTC) - timedelta(days=400)
        async with store.session_factory() as db:
            for i in range(7):
                db.add(
                    AuditLogRow(
                        id=f"a{i}",
                        timestamp=old,
                        actor_email="x",
                        actor_role="r",
                        auth_type="t",
                        action="a",
                        resource_type="r",
                    )
                )
            await db.commit()
        with _statements(store) as seen:
            assert await store.purge_audit_logs(datetime.now(UTC), batch_size=3) == 7
        deletes = [s for s in seen if s.startswith("delete from audit_logs")]
        assert len(deletes) == 3 and all("limit" in s for s in deletes)

        for i in range(3):
            await _session(store, f"r{i}")
            await store.save_session_recording(
                session_id=f"r{i}",
                namespace=NS,
                agent_name="bot",
                content_type="audio/wav",
                size_bytes=1,
                storage_uri=f"s3://b/r{i}.wav",
            )
        storage = _FlakyStorage({"s3://b/r1.wav"})
        ctx = SimpleNamespace(
            settings=GatewaySettings(
                auth_mode="optional",
                session_event_retention_days=1,
                webhook_delivery_retention_days=0,
                session_retention_days=0,
                audit_log_retention_days=0,
                agent_revision_retention_count=0,
            ),
            sessions=store,
            recordings=storage,
        )
        async with store.session_factory() as db:
            await db.execute(update(type_session()).values(started_at=old))
            await db.commit()
        stats = await run_retention_sweep_once(ctx)
        assert stats["session_recordings"] == 2
        assert sorted(storage.deleted) == ["s3://b/r0.wav", "s3://b/r2.wav"]
        # The row whose object delete failed is kept for the next sweep.
        assert await store.get_session_recording("r1") is not None
        assert await store.get_session_recording("r0") is None
        storage.failing.clear()
        assert (await run_retention_sweep_once(ctx))["session_recordings"] == 1
        assert await store.get_session_recording("r1") is None
    finally:
        await store.close()


async def test_retention_batches_stop_at_deadline(db_url: str) -> None:
    store = await _store(db_url)
    try:
        old = datetime.now(UTC) - timedelta(days=10)
        async with store.session_factory() as db:
            for i in range(6):
                db.add(
                    WebhookDeliveryRow(
                        id=f"d{i}", webhook_id="w", event_type="e", success=True, created_at=old
                    )
                )
            await db.commit()
        # An already-passed deadline still runs one batch, then stops (the next sweep resumes).
        assert (
            await store.purge_webhook_deliveries(datetime.now(UTC), batch_size=2, deadline=0) == 2
        )
        assert await store.purge_webhook_deliveries(datetime.now(UTC), batch_size=2) == 4
    finally:
        await store.close()


async def test_old_sessions_purge_removes_events_then_sessions(db_url: str) -> None:
    store = await _store(db_url)
    try:
        await _session(store, "old")
        await store.complete_session("old", status="completed")
        await _session(store, "live")
        async with store.session_factory() as db:
            await db.execute(
                update(type_session()).values(started_at=datetime.now(UTC) - timedelta(days=99))
            )
            await db.commit()
        assert await store.purge_old_sessions(datetime.now(UTC), batch_size=1) == 1
        assert await store.get_session("old") is None
        assert await store.get_session("live") is not None  # active sessions are never purged
        async with store.session_factory() as db:
            left = (
                await db.execute(text("SELECT COUNT(*) FROM session_events WHERE session_id='old'"))
            ).scalar_one()
        assert left == 0
    finally:
        await store.close()


# ---------- audit namespace, keyset, filtered streaming export ----------


async def test_audit_namespace_keyset_and_filters(db_url: str) -> None:
    store = await _store(db_url)
    try:
        for i in range(5):
            await store.append_audit_log(
                "a@x", "admin", "jwt", "agent.deploy", "agent", f"r{i}", namespace=NS
            )
        await store.append_audit_log(
            "b@x", "admin", "jwt", "user.create", "user", "u", namespace="b"
        )
        await store.append_audit_log("c@x", "system_admin", "jwt", "cluster.op", "x")  # no ns

        page1 = await store.list_audit_logs(limit=2, namespaces=[NS])
        page2 = await store.list_audit_logs(
            limit=2, namespaces=[NS], before=(page1[-1].timestamp, page1[-1].id)
        )
        page3 = await store.list_audit_logs(
            limit=2, namespaces=[NS], before=(page2[-1].timestamp, page2[-1].id)
        )
        ids = [r.id for r in page1 + page2 + page3]
        assert len(ids) == len(set(ids)) == 5
        assert {r.resourceId for r in page1 + page2 + page3} == {f"r{i}" for i in range(5)}

        pages = [p async for p in store.iter_audit_logs(action="agent.deploy", page_size=2)]
        assert [len(p) for p in pages] == [2, 2, 1]
        assert [r.actorEmail for p in pages for r in p] == ["a@x"] * 5
        assert len(await store.list_audit_logs(actor_email="c@x")) == 1
    finally:
        await store.close()


@pytest.fixture
def gateway_settings(tmp_path: Path) -> dict[str, Any]:
    return dict(
        auth_mode="enforced",
        jwt_secret="review-fixes-db-jwt-secret-32-chars-min",
        internal_auth_secret="review-fixes-db-internal-secret",
        admin_email="admin@db.local",
        admin_password="password123",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
        db_stats_cache_seconds=0,
    )


async def test_audit_routes_scope_org_admins_and_export_filters(
    client: Any, app: Any, admin_headers: dict[str, str], login: Any
) -> None:
    store: SessionStore = app.state.ctx.sessions
    await store.create_project("Team A", NS)
    for i in range(3):
        await store.append_audit_log(
            "a@x", "admin", "jwt", "agent.deploy", "agent", f"r{i}", namespace=NS
        )
    await store.append_audit_log("a@x", "admin", "jwt", "agent.delete", "agent", "z", namespace=NS)

    created = await client.post(
        "/v1/admin/users",
        headers=admin_headers,
        json={
            "email": "orgadmin@db.local",
            "name": "Org Admin",
            "password": "orgadmin-password",
            "role": "admin",
            "allowedNamespaces": [NS],
        },
    )
    assert created.status_code == 200, created.text
    oa = await login(client, "orgadmin@db.local", "orgadmin-password")
    assert (await client.get("/v1/audit-logs", headers=oa)).status_code == 403
    assert (await client.get("/v1/audit-logs?namespace=team-b", headers=oa)).status_code == 403
    own = await client.get(f"/v1/audit-logs?namespace={NS}&limit=2", headers=oa)
    assert own.status_code == 200 and len(own.json()) == 2
    nxt = await client.get(
        f"/v1/audit-logs?namespace={NS}&limit=2&cursor={own.headers['X-Next-Cursor']}", headers=oa
    )
    assert len(nxt.json()) == 2
    assert {r["id"] for r in own.json()}.isdisjoint({r["id"] for r in nxt.json()})

    export = await client.get(
        "/v1/audit-logs/export?format=json&action=agent.deploy", headers=admin_headers
    )
    assert export.status_code == 200
    rows = json.loads(export.text)
    assert len(rows) == 3 and {r["action"] for r in rows} == {"agent.deploy"}
    csv_export = await client.get(
        f"/v1/audit-logs/export?format=csv&namespace={NS}&actor=a@x", headers=oa
    )
    assert csv_export.status_code == 200
    assert csv_export.text.count("\n") == 1 + 4  # header + this tenant's 4 rows

    # record_audit tags entries with the namespace from details.
    await client.post(
        "/v1/webhooks",
        headers=admin_headers,
        json={"name": "w", "url": "https://hooks.example.com/x", "namespace": NS},
    )
    tagged = await store.list_audit_logs(action="webhook.create", namespaces=[NS])
    assert len(tagged) == 1


# ---------- SCIM scope in SQL ----------


async def test_scim_scope_is_an_exact_sql_subset(db_url: str) -> None:
    store = await _store(db_url)
    try:
        layout = {
            "a@x": ["team-a"],
            "ab@x": ["team-a", "team-b"],
            "b@x": ["team-b"],
            "prefix@x": ["team-ab"],
            "none@x": [],
            "star@x": ["*"],
        }
        for email, nss in layout.items():
            await store.create_scim_user(email=email, name=email, allowed_namespaces=nss or ["x"])
            if not nss:
                user = await store.get_user_by_email(email)
                assert user is not None
                await store.update_scim_user(user.id, allowed_namespaces=[])
        await store.create_scim_user(
            email="admin@x", name="admin", role="system_admin", allowed_namespaces=["team-a"]
        )
        for i in range(4):
            await store.create_scim_user(
                email=f"bulk{i}@x", name="b", allowed_namespaces=["team-a"]
            )

        def emails(users: list[Any]) -> set[str]:
            return {u.email for u in users}

        kwargs: dict[str, Any] = {
            "auth_providers": ("scim", "saml"),
            "exclude_roles": ("system_admin",),
        }
        page, total = await store.list_users_paginated(scope=["team-a"], limit=100, **kwargs)
        assert emails(page) == {"a@x"} | {f"bulk{i}@x" for i in range(4)}
        assert total == 5
        page, total = await store.list_users_paginated(
            scope=["team-a", "team-b"], limit=100, **kwargs
        )
        assert emails(page) == {"a@x", "ab@x", "b@x"} | {f"bulk{i}@x" for i in range(4)}

        # Offset and keyset paging both walk every in-scope user with an exact total.
        seen: list[str] = []
        after = None
        while True:
            page, total = await store.list_users_paginated(
                scope=["team-a"], limit=2, after=after, **kwargs
            )
            seen.extend(u.email for u in page)
            if len(page) < 2:
                break
            after = (page[-1].createdAt, page[-1].id)
        assert len(seen) == len(set(seen)) == total == 5
        third, _ = await store.list_users_paginated(scope=["team-a"], offset=4, limit=2, **kwargs)
        assert len(third) == 1

        found, n = await store.list_users_paginated(email="AB@X", **kwargs)
        assert n == 1 and found[0].email == "ab@x"
    finally:
        await store.close()


async def test_scim_external_id_lookup_uses_lower(db_url: str) -> None:
    store = await _store(db_url)
    try:
        await store.create_scim_user(email="e@x", name="e", external_id="Ext-ID-1")
        with _statements(store) as seen:
            found, total = await store.list_users_paginated(external_id="ext-id-1")
        assert total == 1 and found[0].email == "e@x"
        assert any("lower(users.external_id)" in s for s in seen)
        assert not any("coalesce(users.external_id" in s for s in seen)
    finally:
        await store.close()


# ---------- stats cache ----------


async def test_total_count_and_analytics_are_cached_per_scope(tmp_path: Path) -> None:
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 's.db'}", stats_cache_seconds=60)
    await store.init_db()
    try:
        await _session(store, "s1")
        assert await store.count_sessions(NS) == (1, 1)
        await _session(store, "s2")
        # Active stays live (index-bounded); the full-table total is served from the cache
        # (never shown below the live active count).
        assert await store.count_sessions(NS) == (2, 2)
        await store.complete_session("s1")
        await store.complete_session("s2")
        assert await store.count_sessions(NS) == (0, 1)
        store._stats_cache.clear()  # noqa: SLF001 - TTL elapsed
        assert await store.count_sessions(NS) == (0, 2)
        await _session(store, "s3", ns="team-b")
        assert await store.count_sessions("team-b") == (1, 1)  # separate scope key
        a1 = await store.compute_session_analytics(namespace=NS)
        await _session(store, "s4")
        assert (await store.compute_session_analytics(namespace=NS)).totalSessions == (
            a1.totalSessions
        )
        assert (await store.compute_session_analytics(namespaces=["team-b"])).totalSessions == 1
    finally:
        await store.close()


# ---------- keyset lists ----------


async def test_lists_page_by_keyset_and_filter_in_sql(db_url: str) -> None:
    store = await _store(db_url)
    try:
        for i in range(5):
            await store.create_project(f"p{i}", f"ns-{i}")
            await store.create_webhook(f"w{i}", "https://h.example/x", ["*"], f"ns-{i}")
            await store.create_api_key(f"k{i}", allowed_namespaces=[f"ns-{i}"])
        await store.create_api_key("admin", role="system_admin")

        first = await store.list_projects(limit=2)
        rest = await store.list_projects(after=(first[-1].createdAt, first[-1].id))
        assert [p.name for p in first + rest] == [f"p{i}" for i in range(5)]
        assert [p.namespace for p in await store.list_projects(namespaces=["ns-3"])] == ["ns-3"]

        hooks = await store.list_webhooks(namespaces=["ns-1", "ns-2"])
        assert {h.namespace for h in hooks} == {"ns-1", "ns-2"}
        h1 = await store.list_webhooks(limit=3)
        h2 = await store.list_webhooks(before=(h1[-1].createdAt, h1[-1].id))
        assert len(h1 + h2) == 5 and len({h.id for h in h1 + h2}) == 5

        keys = await store.list_api_keys(
            exclude_roles=("system_admin",), within_namespaces=["ns-0", "ns-1"]
        )
        assert {k.name for k in keys} == {"k0", "k1"}
        assert len(await store.list_api_keys()) == 6  # defaults unchanged: everything

        assert decode_cursor(encode_cursor(first[0].createdAt, "id-1"))[1] == "id-1"
        with pytest.raises(ValueError):
            decode_cursor("not-a-cursor")
    finally:
        await store.close()


async def test_list_sessions_search_and_before_cursor(db_url: str) -> None:
    store = await _store(db_url)
    try:
        for i, agent in enumerate(["Support_Bot", "sales-bot", "support-bot", "x%y"]):
            await _session(store, f"sess-{i}", agent=agent)
        found = await store.list_sessions(search="SUPPORT")
        assert {s.agentName for s in found} == {"Support_Bot", "support-bot"}
        assert [s.agentName for s in await store.list_sessions(search="_")] == ["Support_Bot"]
        assert [s.agentName for s in await store.list_sessions(search="%")] == ["x%y"]
        assert {s.sessionId for s in await store.list_sessions(search="pod-sess-1")} == {"sess-1"}

        all_rows = await store.list_sessions()
        page1 = await store.list_sessions(limit=2)
        page2 = await store.list_sessions(
            limit=2, before=(page1[-1].startedAt, page1[-1].sessionId)
        )
        assert [s.sessionId for s in page1 + page2] == [s.sessionId for s in all_rows]
    finally:
        await store.close()


# ---------- pool settings, migrations ----------


def test_pool_size_comes_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICEPLANE_DB_POOL_SIZE", "7")
    monkeypatch.setenv("VOICEPLANE_DB_MAX_OVERFLOW", "3")
    store = SessionStore("postgresql+asyncpg://u:p@127.0.0.1:1/db")
    assert store.engine.pool.size() == 7
    assert store.engine.pool._max_overflow == 3  # noqa: SLF001
    explicit = SessionStore("postgresql+asyncpg://u:p@127.0.0.1:1/db", pool_size=2, max_overflow=0)
    assert explicit.engine.pool.size() == 2
    sqlite = SessionStore("sqlite+aiosqlite:///:memory:")  # no pool sizing for SQLite
    assert sqlite.engine.dialect.name == "sqlite"


def test_migrations_runner_runs_standalone(tmp_path: Path) -> None:
    db = tmp_path / "standalone.db"
    env = {"VOICEPLANE_DATABASE_URL": f"sqlite+aiosqlite:///{db}", "PATH": "/usr/bin:/bin"}
    res = subprocess.run(
        [sys.executable, "-m", "voiceplane_gateway.migrations_runner"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    import sqlite3

    with sqlite3.connect(db) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        cols = {r[1] for r in conn.execute("PRAGMA table_info(webhook_deliveries)")}
        audit_cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_logs)")}
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(users)")}
    assert version == "0011_scaling_indexes_concurrent"
    assert "lease_token" in cols and "namespace" in audit_cols
    assert "ix_users_lower_external_id" in indexes
    # Idempotent: a second run (e.g. the gateway's own startup upgrade) is a no-op.
    again = subprocess.run(
        [sys.executable, "-m", "voiceplane_gateway.migrations_runner"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert again.returncode == 0, again.stderr


async def test_old_pod_rows_still_work_after_migration(db_url: str) -> None:
    """Additive schema: rows written without the new columns (previous release) are read and
    claimed normally."""
    store = await _store(db_url)
    try:
        hook = await store.create_webhook("h", "https://h.example/x", ["*"], NS)
        is_pg = store.engine.dialect.name == "postgresql"
        now: object = datetime.now(UTC) if is_pg else datetime.now(UTC).isoformat(" ")
        async with store.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO webhook_deliveries (id, webhook_id, event_type, success, "
                    "attempts, next_retry_at, created_at) VALUES ('old', :w, 'e', :f, 0, :t, :t)"
                ),
                {"w": hook.id, "t": now, "f": False},
            )
            await conn.execute(
                text(
                    "INSERT INTO audit_logs (id, timestamp, actor_email, actor_role, auth_type, "
                    "action, resource_type, outcome, details_json) "
                    "VALUES ('old-a', :t, 'x', 'r', 't', 'a', 'r', 'success', '{}')"
                ),
                {"t": now},
            )
        claimed = await store.claim_due_webhook_deliveries(now=datetime.now(UTC) + timedelta(1))
        assert [d.id for d, _ in claimed] == ["old"]
        assert [r.id for r in await store.list_audit_logs()] == ["old-a"]
    finally:
        await store.close()


async def test_deleted_org_audit_trail_is_not_inherited_by_a_reused_namespace(db_url: str) -> None:
    store = await _store(db_url)
    try:
        proj = await store.create_project("Old Tenant", NS)
        await store.append_audit_log(
            "a@x", "admin", "jwt", "agent.deploy", "agent", "r", namespace=NS
        )
        assert await store.delete_project(proj.id)
        await store.create_project("New Tenant", NS)
        assert await store.list_audit_logs(namespaces=[NS]) == []
        assert len(await store.list_audit_logs()) == 1  # kept, cluster-level only
    finally:
        await store.close()


async def test_batches_after_a_renumber_use_a_bounded_identity_read(db_url: str) -> None:
    store = await _store(db_url)
    try:
        await _session(store, "s1")
        gw = SessionEventInput(offsetMs=1, category="dtmf", eventType="dtmf.sent", title="dtmf")
        assert await store.append_session_events("s1", [gw]) == 1  # takes seq 1
        first = [_runner_ev(i, i * 10) for i in range(1, 5)]
        assert await store.append_session_events("s1", first) == 4  # seq 1 renumbered to 5
        with _statements(store) as seen:
            second = [_runner_ev(i, i * 10) for i in range(5, 9)]
            assert await store.append_session_events("s1", second) == 4
        reads = [s for s in seen if s.startswith("select session_events.timestamp")]
        assert reads and all("session_events.seq >=" in s for s in reads)
        timeline = await store.get_session_timeline("s1")
        assert timeline is not None
        assert sum(e.title.startswith("runner-") for e in timeline.events) == 8
    finally:
        await store.close()


# ---------- delivery attempt honors remaining lease budget ----------


async def test_execute_claimed_delivery_skips_expired_lease_and_caps_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from voiceplane_gateway.webhooks import _execute_claimed_delivery

    post_mock = AsyncMock(return_value=(True, 200, None, False))
    monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", post_mock)
    finish_mock = AsyncMock(return_value=True)
    ctx = SimpleNamespace(
        settings=SimpleNamespace(webhook_lease_seconds=60),
        sessions=SimpleNamespace(finish_webhook_delivery=finish_mock),
    )
    hook = SimpleNamespace(id="h1", url="https://hooks.example.com/e", secret="s", is_active=True)

    # Lease already expired -> must NOT fire HTTP POST (prevents duplicate send)
    expired = SimpleNamespace(
        id="d1",
        attempts=1,
        lease_token="tok-1",
        status_code=None,
        error=None,
        event_type="session.completed",
        payload_json="{}",
        next_retry_at=datetime.now(UTC) - timedelta(seconds=2),
    )
    await _execute_claimed_delivery(ctx, expired, hook, max_attempts=3, lease_seconds=60)  # type: ignore[arg-type]
    post_mock.assert_not_awaited()
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.kwargs["success"] is False
