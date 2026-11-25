"""Make agent revision numbers and session event sequence numbers unique (C2).

The (namespace, agent_name, revision_number) and (session_id, seq) indexes were not unique, so
only a per-process lock kept numbering consistent and concurrent gateway replicas could write
duplicates. Existing duplicates are renumbered first (in their current order), then the plain
indexes are replaced with unique ones, which makes the writers' IntegrityError retry effective.

Revision ID: 0008_unique_revision_and_event_numbers
Revises: 0007_indexes_and_retention
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_unique_revision_and_event_numbers"
down_revision: str | Sequence[str] | None = "0007_indexes_and_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_REV_OLD = "ix_agent_revisions_ns_agent_num"
_REV_NEW = "uq_agent_revisions_ns_agent_num"
_EV_OLD = "ix_session_events_session_seq"
_EV_NEW = "uq_session_events_session_seq"


def _renumber(
    bind: sa.Connection,
    table: str,
    group_cols: list[str],
    num_col: str,
    order_cols: list[str],
) -> None:
    """Renumber ``num_col`` 1..N inside every group that currently has a duplicate number."""
    groups_sql = ", ".join(group_cols)
    dup_groups = bind.execute(
        sa.text(
            f"SELECT DISTINCT {groups_sql} FROM ("  # noqa: S608 - fixed identifiers only
            f"SELECT {groups_sql}, {num_col} FROM {table} "
            f"GROUP BY {groups_sql}, {num_col} HAVING COUNT(*) > 1) d"
        )
    ).fetchall()
    where = " AND ".join(f"{c} = :{c}" for c in group_cols)
    order = ", ".join([num_col, *order_cols])
    for group in dup_groups:
        params = dict(zip(group_cols, group, strict=True))
        ids = bind.execute(
            sa.text(f"SELECT id FROM {table} WHERE {where} ORDER BY {order}"),  # noqa: S608
            params,
        ).scalars()
        for new_num, row_id in enumerate(list(ids), start=1):
            bind.execute(
                sa.text(f"UPDATE {table} SET {num_col} = :n WHERE id = :id"),  # noqa: S608
                {"n": new_num, "id": row_id},
            )


def _drop_index_if_exists(inspector: sa.Inspector, table: str, name: str) -> None:
    if name in {idx["name"] for idx in inspector.get_indexes(table)}:
        op.drop_index(name, table_name=table)


def upgrade() -> None:
    bind = op.get_bind()
    _renumber(
        bind,
        "agent_revisions",
        ["namespace", "agent_name"],
        "revision_number",
        ["created_at", "id"],
    )
    _renumber(bind, "session_events", ["session_id"], "seq", ["timestamp", "id"])

    inspector = sa.inspect(bind)
    _drop_index_if_exists(inspector, "agent_revisions", _REV_OLD)
    _drop_index_if_exists(inspector, "session_events", _EV_OLD)
    op.create_index(
        _REV_NEW,
        "agent_revisions",
        ["namespace", "agent_name", "revision_number"],
        unique=True,
    )
    op.create_index(_EV_NEW, "session_events", ["session_id", "seq"], unique=True)


def downgrade() -> None:
    op.drop_index(_EV_NEW, table_name="session_events")
    op.drop_index(_REV_NEW, table_name="agent_revisions")
    op.create_index(_EV_OLD, "session_events", ["session_id", "seq"])
    op.create_index(_REV_OLD, "agent_revisions", ["namespace", "agent_name", "revision_number"])
