"""Gateway database layer: tenant scoping, migrations, session completion, usage reconcile,
webhook leases and timeline caps."""

from __future__ import annotations

import io
import logging
import sqlite3
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from voiceplane_common.models import SessionEventInput
from voiceplane_gateway.db import (
    OrgUsageMonthlyRow,
    SessionStore,
    WebhookDeliveryRow,
    _ns_subset_clause,
)
from voiceplane_gateway.migrations_runner import MIGRATIONS_DIR, run_alembic_migrations


async def _sqlite_store(tmp_path: Path, name: str = "test.db") -> SessionStore:
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / name}")
    await store.init_db()
    return store


# ---------- empty-scope records hidden from tenant queries ----------


async def test_db_list_users_and_api_keys_exclude_empty_scope(tmp_path: Path) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        proj = await store.create_project(name="org-a", namespace="org-a")
        await store.create_project(name="org-b", namespace="org-b")

        user_a = await store.create_user(
            email="alice@org-a.example",
            name="Alice",
            role="operator",
            password="StrongPassword123!",
            allowed_namespaces=["org-a"],
        )
        user_b = await store.create_user(
            email="bob@org-b.example",
            name="Bob",
            role="operator",
            password="StrongPassword123!",
            allowed_namespaces=["org-b"],
        )
        key_a = await store.create_api_key(
            name="org-a-key",
            key_type="public",
            role="operator",
            created_by="alice@org-a.example",
            allowed_namespaces=["org-a"],
        )
        key_b = await store.create_api_key(
            name="org-b-key",
            key_type="public",
            role="operator",
            created_by="bob@org-b.example",
            allowed_namespaces=["org-b"],
        )

        # Delete org-a -> user_a and key_a now have allowedNamespaces == []
        assert await store.delete_project(proj.id) is True

        # Tenant-scoped listing in org-b must NOT see empty-scope user_a or key_a
        scoped_users = await store.list_users(within_namespaces=["org-b"], max_role="admin")
        assert [u.id for u in scoped_users] == [user_b.id]

        scoped_keys = await store.list_api_keys(include_revoked=True, within_namespaces=["org-b"])
        assert [k.id for k in scoped_keys] == [key_b.id]

        # Wildcard non-admin (exclude_empty=True) also hides empty-scope keys
        no_empty_keys = await store.list_api_keys(include_revoked=True, exclude_empty=True)
        assert key_a.id not in {k.id for k in no_empty_keys}
        assert key_b.id in {k.id for k in no_empty_keys}

        # system_admin (unscoped) still sees the orphaned user and revoked key
        all_users = await store.list_users()
        assert {user_a.id, user_b.id} <= {u.id for u in all_users}
        all_keys = await store.list_api_keys(include_revoked=True)
        assert {key_a.id, key_b.id} <= {k.id for k in all_keys}
    finally:
        await store.close()


# ---------- delete_project strips and revokes tenant-scoped SCIM tokens ----------


async def test_delete_project_strips_and_revokes_scim_tokens(tmp_path: Path) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        proj_a = await store.create_project(name="tenant-a", namespace="tenant-a")
        await store.create_project(name="tenant-b", namespace="tenant-b")

        tok_single = await store.create_scim_token(name="idp-a", allowed_namespaces=["tenant-a"])
        tok_multi = await store.create_scim_token(
            name="idp-ab", allowed_namespaces=["tenant-a", "tenant-b"]
        )
        tok_wild = await store.create_scim_token(name="idp-wild", allowed_namespaces=["*"])

        assert await store.delete_project(proj_a.id) is True

        # Single-org SCIM token must be revoked and fail verification
        assert await store.verify_scim_token(tok_single.token) is None
        # Multi-org SCIM token stays valid for tenant-b only
        verified_multi = await store.verify_scim_token(tok_multi.token)
        assert verified_multi is not None
        assert verified_multi.allowedNamespaces == ["tenant-b"]
        # Wildcard SCIM token is untouched
        verified_wild = await store.verify_scim_token(tok_wild.token)
        assert verified_wild is not None
        assert verified_wild.allowedNamespaces == ["*"]

        by_id = {t.id: t for t in await store.list_scim_tokens()}
        assert by_id[tok_single.id].isRevoked is True
        assert by_id[tok_single.id].allowedNamespaces == []
        assert by_id[tok_multi.id].isRevoked is False
        assert by_id[tok_multi.id].allowedNamespaces == ["tenant-b"]
    finally:
        await store.close()


# ---------- rollback tolerance for unknown newer Alembic revisions ----------


async def test_migrations_runner_tolerates_unknown_newer_revision(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = await _sqlite_store(tmp_path, "rollback.db")
    try:
        async with store.engine.begin() as conn:
            await conn.execute(
                text("UPDATE alembic_version SET version_num = '0099_future_additive_schema'")
            )
        with caplog.at_level(logging.WARNING, logger="voiceplane_gateway.migrations"):
            await run_alembic_migrations(store.engine)
        assert any("0099_future_additive_schema" in r.message for r in caplog.records)
        # Revision stamp stays untouched at the newer version
        async with store.engine.connect() as conn:
            rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert rev == "0099_future_additive_schema"
    finally:
        await store.close()


# ---------- split 0010/0011 concurrent indexes + session advisory lock ----------


async def test_migration_0010_0011_split_and_downgrade_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "split.db"
    store = SessionStore(f"sqlite+aiosqlite:///{db_path}")
    try:
        # Upgrade step-by-step: 0010 adds table/columns without the 5 scaling indexes
        async with store.engine.connect() as conn:
            from voiceplane_gateway.migrations_runner import _build_alembic_config

            await conn.run_sync(
                lambda c: command.upgrade(_build_alembic_config(c), "0010_scaling_usage_leases")
            )
            audit_indexes_10 = await conn.run_sync(
                lambda c: {i["name"] for i in inspect(c).get_indexes("audit_logs")}
            )
            user_indexes_10 = await conn.run_sync(
                lambda c: {i["name"] for i in inspect(c).get_indexes("users")}
            )
            assert "ix_audit_logs_ns_ts" not in audit_indexes_10
            assert "ix_users_lower_external_id" not in user_indexes_10

        # Upgrade to head (0011) creates all 5 indexes
        await run_alembic_migrations(store.engine)
        with sqlite3.connect(db_path) as raw:
            rev = raw.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            audit_idx = {r[1] for r in raw.execute("PRAGMA index_list(audit_logs)")}
            wh_idx = {r[1] for r in raw.execute("PRAGMA index_list(webhooks)")}
            user_idx = {r[1] for r in raw.execute("PRAGMA index_list(users)")}
        assert rev == "0011_scaling_indexes_concurrent"
        assert {"ix_audit_logs_ns_ts", "ix_audit_logs_action_ts", "ix_audit_logs_actor_ts"} <= (
            audit_idx
        )
        assert "ix_webhooks_ns_active" in wh_idx
        assert "ix_users_lower_external_id" in user_idx

        # Downgrade 0011 -> 0010 drops the 5 indexes while keeping 0010 table/columns
        async with store.engine.connect() as conn:
            from voiceplane_gateway.migrations_runner import _build_alembic_config

            await conn.run_sync(
                lambda c: command.downgrade(_build_alembic_config(c), "0010_scaling_usage_leases")
            )
        with sqlite3.connect(db_path) as raw:
            rev_down = raw.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            audit_idx_down = {r[1] for r in raw.execute("PRAGMA index_list(audit_logs)")}
            audit_cols = {r[1] for r in raw.execute("PRAGMA table_info(audit_logs)")}
        assert rev_down == "0010_scaling_usage_leases"
        assert "ix_audit_logs_ns_ts" not in audit_idx_down
        assert "namespace" in audit_cols
    finally:
        await store.close()


def test_offline_postgresql_sql_uses_lock_timeout_and_concurrent_indexes() -> None:
    """Offline PostgreSQL DDL check: 0010 sets lock_timeout; 0011 builds indexes CONCURRENTLY."""
    buf = io.StringIO()
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", "postgresql://user:pass@localhost/voiceplane")
    cfg.output_buffer = buf
    command.upgrade(cfg, "0009_scim_token_namespaces:0011_scaling_indexes_concurrent", sql=True)
    ddl = buf.getvalue()

    assert "SET LOCAL lock_timeout = '10s'" in ddl
    for idx in (
        "ix_audit_logs_ns_ts",
        "ix_audit_logs_action_ts",
        "ix_audit_logs_actor_ts",
        "ix_webhooks_ns_active",
        "ix_users_lower_external_id",
    ):
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {idx}" in ddl
    # 0010 commits before 0011 starts its autocommit CONCURRENTLY block
    assert ddl.index("SET LOCAL lock_timeout = '10s'") < ddl.index(
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_audit_logs_ns_ts"
    )


async def test_run_alembic_migrations_uses_session_advisory_lock_on_pg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify PostgreSQL uses session-level pg_advisory_lock/unlock on engine.connect()."""
    executed_sql: list[str] = []

    class _FakeConn:
        def __init__(self) -> None:
            self._in_tx = False

        def in_transaction(self) -> bool:
            return self._in_tx

        async def execute(self, stmt):  # noqa: ANN001
            executed_sql.append(str(stmt))
            self._in_tx = True

        async def commit(self) -> None:
            executed_sql.append("COMMIT")
            self._in_tx = False

        async def rollback(self) -> None:
            executed_sql.append("ROLLBACK")
            self._in_tx = False

        async def run_sync(self, fn):  # noqa: ANN001
            assert self._in_tx is False, "must not be inside a transaction when Alembic runs"
            executed_sql.append("UPGRADE_SYNC")

    class _ConnectCM:
        def __init__(self, conn: _FakeConn) -> None:
            self._conn = conn

        async def __aenter__(self) -> _FakeConn:
            return self._conn

        async def __aexit__(self, *_exc) -> None:
            return None

    class _FakeEngine:
        dialect = postgresql.dialect()

        def connect(self) -> _ConnectCM:
            return _ConnectCM(_FakeConn())

        def begin(self):  # pragma: no cover - must never be called
            raise AssertionError("run_alembic_migrations must not wrap migrations in engine.begin")

    await run_alembic_migrations(_FakeEngine())  # type: ignore[arg-type]
    assert any("pg_advisory_lock(" in s for s in executed_sql)
    assert any("pg_advisory_unlock(" in s for s in executed_sql)
    assert not any("pg_advisory_xact_lock" in s for s in executed_sql)
    lock_i = next(i for i, s in enumerate(executed_sql) if "pg_advisory_lock(" in s)
    sync_i = executed_sql.index("UPGRADE_SYNC")
    unlock_i = next(i for i, s in enumerate(executed_sql) if "pg_advisory_unlock(" in s)
    assert lock_i < sync_i < unlock_i


# ---------- complete_session returns committed record even if timeline insert fails ----------


async def test_complete_session_returns_record_when_completion_event_insert_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        await store.create_session(
            session_id="sess-h7",
            agent_name="bot",
            namespace="acme",
            pod_name="bot-pod-1",
            revision="rev1",
            transport="websocket",
            metadata={"roomName": "acme_room-1"},
        )

        # Make every second session_factory() commit fail with IntegrityError (completion event)
        orig_factory = store.session_factory
        calls = 0

        class _FlakyCM:
            def __init__(self, inner) -> None:  # noqa: ANN001
                self._inner = inner

            async def __aenter__(self):
                sess = await self._inner.__aenter__()
                sess.commit = AsyncMock(
                    side_effect=IntegrityError("stmt", {}, Exception("seq collision"))
                )
                return sess

            async def __aexit__(self, *exc):
                return await self._inner.__aexit__(*exc)

        def flaky_factory():
            nonlocal calls
            calls += 1
            cm = orig_factory()
            return _FlakyCM(cm) if calls >= 2 else cm

        monkeypatch.setattr(store, "session_factory", flaky_factory)
        with caplog.at_level(logging.WARNING, logger="voiceplane_gateway.db"):
            committed = await store.complete_session(
                "sess-h7", status="completed", exit_reason="done"
            )
        assert committed is not None
        assert committed.sessionId == "sess-h7"
        assert committed.status == "completed"
        assert committed.exitReason == "done"
        assert committed.endedAt is not None
        assert any("completion timeline event" in r.message for r in caplog.records)
    finally:
        await store.close()


# ---------- reconcile_org_usage retention guard, locking, chunking ----------


async def test_reconcile_org_usage_only_raises_under_short_retention_and_chunks(
    tmp_path: Path,
) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        # create_session bumps the rollup for the real current month, so the test works in
        # that month: `now` is its 20th, when a 7-day retention cutoff falls inside the month.
        month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        now = month_start + timedelta(days=19, hours=12)
        month = month_start.strftime("%Y-%m")
        # Seed 10 orgs with higher rollup counts than remain in sessions (simulating purged rows)
        async with store.session_factory() as db:
            for i in range(10):
                db.add(
                    OrgUsageMonthlyRow(
                        namespace=f"org-{i}",
                        month=month,
                        session_count=50,
                        settled_ms=600_000,
                        updated_at=now,
                    )
                )
            await db.commit()

        # org-0 has 1 session in sessions table (count=1 < 50); org-new has 2 sessions (unseeded)
        await store.create_session(
            session_id="s-org0",
            agent_name="b",
            namespace="org-0",
            pod_name="p0",
            revision="r1",
            transport="websocket",
        )
        # Backdate started_at to the 18th so it falls in `now`'s month, before `now`
        async with store.session_factory() as db:
            await db.execute(
                text("UPDATE sessions SET started_at = :ts, duration_ms = 120000"),
                {"ts": (month_start + timedelta(days=17, hours=10)).strftime("%Y-%m-%d %H:%M:%S")},
            )
            await db.commit()

        # Short retention (7 days on the 20th -> cutoff the 13th > the 1st): must NOT lower or zero!
        written = await store.reconcile_org_usage(now=now, session_retention_days=7, batch_size=3)
        assert written >= 1

        async with store.session_factory() as db:
            rows = {
                r.namespace: (r.session_count, r.settled_ms)
                for r in (
                    await db.execute(
                        select(OrgUsageMonthlyRow).where(OrgUsageMonthlyRow.month == month)
                    )
                )
                .scalars()
                .all()
            }
        # org-0 was bumped 50 -> 51 by create_session; org-1..9 stay at 50 (never lowered/zeroed!)
        assert rows["org-0"] == (51, 600_000)
        for i in range(1, 10):
            assert rows[f"org-{i}"] == (50, 600_000)

        # Long retention (90 days -> cutoff before the 1st): full reconcile chunks all 10 orgs
        written_full = await store.reconcile_org_usage(
            now=now, session_retention_days=90, batch_size=3
        )
        assert written_full == 10
        async with store.session_factory() as db:
            rows_after = {
                r.namespace: (r.session_count, r.settled_ms)
                for r in (
                    await db.execute(
                        select(OrgUsageMonthlyRow).where(OrgUsageMonthlyRow.month == month)
                    )
                )
                .scalars()
                .all()
            }
        assert rows_after["org-0"] == (1, 120_000)
        assert rows_after["org-9"] == (0, 0)
    finally:
        await store.close()


# ---------- deterministic get_project_by_org & name check ----------


async def test_get_project_by_org_is_deterministic_when_name_matches_other_namespace(
    tmp_path: Path,
) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        p1 = await store.create_project(name="acme", namespace="ns-one")
        p2 = await store.create_project(name="other-name", namespace="acme")

        assert await store.is_registered_project_name("acme") is True
        assert await store.is_registered_project_name("missing") is False

        # Must resolve namespace match first ("acme" -> p2) and never raise MultipleResultsFound
        resolved = await store.get_project_by_org("acme")
        assert resolved is not None
        assert resolved.id == p2.id
        # Name-only lookup still resolves when no namespace matches
        by_name = await store.get_project_by_org("other-name")
        assert by_name is not None and by_name.id == p2.id
        assert p1.id != p2.id
    finally:
        await store.close()


# ---------- claim_due_webhook_deliveries SQL lease ----------


async def test_claim_due_webhook_deliveries_sets_fresh_lease(tmp_path: Path) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        hook = await store.create_webhook(
            name="h", url="https://hooks.example.com/a", events=["session.completed"]
        )
        await store.record_webhook_delivery(
            webhook_id=hook.id,
            event_type="session.completed",
            payload_json='{"ok": true}',
            status_code=None,
            success=False,
            attempts=0,
            next_retry_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        before = datetime.now(UTC)
        claimed = await store.claim_due_webhook_deliveries(limit=5, lease_seconds=45)
        after = datetime.now(UTC)
        assert len(claimed) == 1
        delivery, _ = claimed[0]
        assert delivery.next_retry_at is not None
        lease_until = (
            delivery.next_retry_at
            if delivery.next_retry_at.tzinfo is not None
            else delivery.next_retry_at.replace(tzinfo=UTC)
        )
        assert before + timedelta(seconds=44) <= lease_until <= after + timedelta(seconds=46)
    finally:
        await store.close()


def test_postgresql_interval_expression_compiles() -> None:
    from sqlalchemy import func, update

    stmt = (
        update(WebhookDeliveryRow)
        .where(WebhookDeliveryRow.next_retry_at <= func.now())
        .values(next_retry_at=func.now() + text("INTERVAL '60 seconds'"))
    )
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert "now() + INTERVAL '60 seconds'" in compiled


# ---------- out-of-cap ev.seq does not drop valid ev.seq=None events ----------


async def test_out_of_cap_seq_does_not_drop_valid_unnumbered_events(tmp_path: Path) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        await store.create_session(
            session_id="sess-l7",
            agent_name="bot",
            namespace="acme",
            pod_name="p1",
            revision="r1",
            transport="websocket",
        )
        events = [
            SessionEventInput(
                seq=500, category="lifecycle", eventType="tool.called", title="out-of-cap"
            ),
            SessionEventInput(
                seq=None, category="lifecycle", eventType="turn.started", title="valid-loose-1"
            ),
            SessionEventInput(
                seq=None, category="lifecycle", eventType="turn.stopped", title="valid-loose-2"
            ),
            SessionEventInput(
                seq=2, category="lifecycle", eventType="custom", title="valid-explicit"
            ),
        ]
        accepted = await store.append_session_events("sess-l7", events, max_events_per_session=50)
        assert accepted == 3
        timeline = await store.get_session_timeline("sess-l7")
        assert timeline is not None
        titles = {e.title for e in timeline.events}
        assert {"valid-loose-1", "valid-loose-2", "valid-explicit"} <= titles
        assert "out-of-cap" not in titles
    finally:
        await store.close()


# ---------- _ns_subset_clause handles 1,200+ namespaces on SQLite ----------


async def test_ns_subset_clause_handles_1200_namespaces_on_sqlite(tmp_path: Path) -> None:
    store = await _sqlite_store(tmp_path)
    try:
        big_scope = [f"tenant-{i}" for i in range(1200)]
        in_user = await store.create_user(
            email="in@example.com",
            name="In",
            role="operator",
            password="StrongPassword123!",
            allowed_namespaces=["tenant-1", "tenant-1199"],
        )
        out_user = await store.create_user(
            email="out@example.com",
            name="Out",
            role="operator",
            password="StrongPassword123!",
            allowed_namespaces=["tenant-1", "other-ns"],
        )
        wild_user = await store.create_user(
            email="wild@example.com",
            name="Wild",
            role="admin",
            password="StrongPassword123!",
            allowed_namespaces=["*"],
        )
        corrupt_user = await store.create_user(
            email="corrupt@example.com",
            name="Corrupt",
            role="viewer",
            password="StrongPassword123!",
            allowed_namespaces=["tenant-5"],
        )
        async with store.session_factory() as db:
            await db.execute(
                text("UPDATE users SET allowed_namespaces_json = 'not-json' WHERE id = :id"),
                {"id": corrupt_user.id},
            )
            await db.commit()

        found = await store.list_users(within_namespaces=big_scope)
        assert [u.id for u in found] == [in_user.id]

        page, total = await store.list_users_paginated(scope=big_scope)
        assert total == 1
        assert [u.id for u in page] == [in_user.id]

        in_key = await store.create_api_key(
            name="in-key",
            key_type="public",
            role="operator",
            created_by="in@example.com",
            allowed_namespaces=["tenant-10", "tenant-999"],
        )
        await store.create_api_key(
            name="out-key",
            key_type="public",
            role="operator",
            created_by="out@example.com",
            allowed_namespaces=["tenant-10", "outside"],
        )
        keys = await store.list_api_keys(within_namespaces=big_scope)
        assert [k.id for k in keys] == [in_key.id]
        assert out_user.id != wild_user.id
    finally:
        await store.close()


def test_ns_subset_clause_postgresql_large_scope_uses_chunked_regexp() -> None:
    from voiceplane_gateway.db import UserRow

    big_scope = [f"tenant-{i}" for i in range(600)]
    clause = _ns_subset_clause(
        UserRow.allowed_namespaces_json,
        big_scope,
        allow_empty=False,
        dialect="postgresql",
    )
    sql = str(clause.compile(dialect=postgresql.dialect()))
    assert sql.count("regexp_replace(") == 3


# ---------- no Python 3.12 sqlite3 datetime adapter DeprecationWarning ----------


async def test_full_sqlite_migration_emits_no_datetime_adapter_warning(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "clean_warnings.db"
    store = SessionStore(f"sqlite+aiosqlite:///{db_path}")
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", DeprecationWarning)
            await store.init_db()
        dt_warnings = [w for w in caught if "default datetime adapter" in str(w.message).lower()]
        assert dt_warnings == [], [str(w.message) for w in dt_warnings]
    finally:
        await store.close()
