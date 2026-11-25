"""Revision and timeline numbering stay unique across gateway replicas (C2): the indexes are
unique, writers retry on collision, and the 0008 migration renumbers pre-existing duplicates."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from voiceplane_common.models import SessionEventInput
from voiceplane_gateway.db import SessionEventRow, SessionStore
from voiceplane_gateway.migrations_runner import _build_alembic_config


def _ev(i: int) -> SessionEventInput:
    return SessionEventInput(offsetMs=i, category="lifecycle", eventType="t", title=f"e{i}")


async def test_two_replicas_never_share_revision_or_event_numbers(db_url: str) -> None:
    a, b = SessionStore(db_url), SessionStore(db_url)  # two "replicas": separate locks and engines
    await a.init_db()
    try:
        await a.create_session(
            session_id="s1",
            agent_name="bot",
            namespace="ns",
            pod_name="p",
            revision="r",
            transport="livekit",
        )
        await asyncio.gather(
            *(
                store.record_agent_revision("ns", "bot", f"rev{i}", {"image": "x"})
                for i in range(6)
                for store in (a, b)
            )
        )
        await asyncio.gather(
            *(store.append_session_events("s1", [_ev(i)]) for i in range(8) for store in (a, b))
        )
        nums = [r.revision_number for r in await a.list_agent_revisions("ns", "bot", limit=100)]
        assert sorted(nums) == list(range(1, 13))
        async with a.session_factory() as db:
            seqs = (
                (await db.execute(text("SELECT seq FROM session_events WHERE session_id='s1'")))
                .scalars()
                .all()
            )
        # create_session writes its own seq-0 lifecycle event; the 16 appended ones follow it.
        assert sorted(seqs) == list(range(17))

        # Completion racing a timeline flush on another replica still completes the session.
        done, _ = await asyncio.gather(
            b.complete_session("s1", status="completed"),
            a.append_session_events("s1", [_ev(i) for i in range(20, 25)]),
        )
        assert done is not None and done.status == "completed"
        async with a.session_factory() as db:
            seqs = (
                (await db.execute(text("SELECT seq FROM session_events WHERE session_id='s1'")))
                .scalars()
                .all()
            )
        assert len(seqs) == len(set(seqs)) == 17 + 5 + 1

        # The index itself refuses a duplicate, whoever writes it.
        async with a.session_factory() as db:
            db.add(
                SessionEventRow(
                    id=str(uuid.uuid4()),
                    session_id="s1",
                    seq=1,
                    category="lifecycle",
                    event_type="dup",
                    title="dup",
                )
            )
            with pytest.raises(IntegrityError):
                await db.commit()
    finally:
        await a.close()
        await b.close()


async def test_migration_0008_renumbers_existing_duplicates(db_url: str) -> None:
    store = SessionStore(db_url)
    # asyncpg binds real datetimes/booleans; SQLite stores the ISO text form.
    is_pg = store.engine.dialect.name == "postgresql"
    now: object = datetime.now(UTC) if is_pg else datetime.now(UTC).isoformat()

    def upgrade_to(conn, target: str) -> None:
        command.upgrade(_build_alembic_config(conn), target)

    try:
        async with store.engine.begin() as conn:
            await conn.run_sync(upgrade_to, "0007_indexes_and_retention")
            for i, num in enumerate([1, 2, 2, 3]):
                await conn.execute(
                    text(
                        "INSERT INTO agent_revisions (id, namespace, agent_name, revision, "
                        "revision_number, spec_json, note, is_rollback, created_at) "
                        "VALUES (:id, 'ns', 'bot', 'r', :n, '{}', '', :rb, :t)"
                    ),
                    {"id": f"rev-{i}", "n": num, "t": now, "rb": False},
                )
            for i, seq in enumerate([1, 1, 2]):
                await conn.execute(
                    text(
                        "INSERT INTO session_events (id, session_id, seq, timestamp, offset_ms, "
                        "category, event_type, actor, title, status, payload_json) "
                        "VALUES (:id, 's1', :s, :t, 0, 'lifecycle', 'x', 'system', 't', 'ok', '{}')"
                    ),
                    {"id": f"ev-{i}", "s": seq, "t": now},
                )
            await conn.run_sync(upgrade_to, "head")

        async with store.engine.connect() as conn:
            revs = (
                await conn.execute(
                    text("SELECT id, revision_number FROM agent_revisions ORDER BY id")
                )
            ).all()
            assert [n for _, n in revs] == [1, 2, 3, 4]
            seqs = (
                (await conn.execute(text("SELECT seq FROM session_events ORDER BY seq")))
                .scalars()
                .all()
            )
            assert seqs == [1, 2, 3]
            indexes = await conn.run_sync(
                lambda c: {
                    i["name"]: bool(i["unique"])
                    for t in ("agent_revisions", "session_events")
                    for i in inspect(c).get_indexes(t)
                }
            )
            assert indexes["uq_agent_revisions_ns_agent_num"] is True
            assert indexes["uq_session_events_session_seq"] is True
            assert "ix_agent_revisions_ns_agent_num" not in indexes
    finally:
        await store.close()


async def test_migration_0009_keeps_legacy_scim_tokens_cluster_wide(db_url: str) -> None:
    store = SessionStore(db_url)
    is_pg = store.engine.dialect.name == "postgresql"
    now: object = datetime.now(UTC) if is_pg else datetime.now(UTC).isoformat()

    def upgrade_to(conn, target: str) -> None:
        command.upgrade(_build_alembic_config(conn), target)

    try:
        async with store.engine.begin() as conn:
            await conn.run_sync(upgrade_to, "0008_unique_revision_and_event_numbers")
            await conn.execute(
                text(
                    "INSERT INTO scim_tokens (id, name, token_prefix, token_hash, created_at) "
                    "VALUES ('legacy', 'okta', 'scim_abc', :h, :t)"
                ),
                {"h": "0" * 64, "t": now},
            )
            await conn.run_sync(upgrade_to, "head")
        scoped = await store.create_scim_token("entra", allowed_namespaces=["tenant-a"])
        by_id = {t.id: t for t in await store.list_scim_tokens()}
        assert by_id["legacy"].allowedNamespaces == ["*"]
        assert by_id[scoped.id].allowedNamespaces == ["tenant-a"]
    finally:
        await store.close()


# UI e2e finding: a runner that resent a batch the gateway had already stored (its flush was
# cancelled mid-request) showed every event twice in the Call Session Viewer.
async def test_a_resent_timeline_batch_is_stored_once(db_url: str) -> None:
    store = SessionStore(db_url)
    await store.init_db()
    try:
        await store.create_session(
            session_id="s1",
            agent_name="bot",
            namespace="ns",
            pod_name="p",
            revision="r",
            transport="livekit",
        )
        t0 = datetime(2026, 11, 26, 3, 39, 46, 986737, tzinfo=UTC)
        t1 = datetime(2026, 11, 26, 3, 39, 47, 120001, tzinfo=UTC)
        batch = [
            SessionEventInput(
                seq=1,
                timestamp=t0,
                offsetMs=237,
                category="transcript",
                eventType="bot.transcript",
                title="Greeting",
            ),
            SessionEventInput(
                seq=2,
                timestamp=t1,
                offsetMs=371,
                category="transcript",
                eventType="bot.transcript",
                title="Second",
            ),
        ]
        assert await store.append_session_events("s1", batch) == 2
        # The same batch again (lost response), then a batch overlapping it by one event.
        assert await store.append_session_events("s1", batch) == 0
        third = SessionEventInput(
            seq=3,
            timestamp=t1,
            offsetMs=372,
            category="transcript",
            eventType="bot.transcript",
            title="Third",
        )
        assert await store.append_session_events("s1", [batch[1], third]) == 1
        # Events without a runner timestamp (gateway-side) are never collapsed.
        assert await store.append_session_events("s1", [_ev(0), _ev(0)]) == 2

        timeline = await store.get_session_timeline("s1")
        assert timeline is not None
        assert [e.title for e in timeline.events].count("Greeting") == 1
        titles = sorted(e.title for e in timeline.events if e.eventType != "session.started")
        assert titles == ["Greeting", "Second", "Third", "e0", "e0"]
    finally:
        await store.close()
