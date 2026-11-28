"""Concurrent scaling indexes split out from revision 0010 (M-3).

Builds the five scaling indexes introduced for DB-2, DB-5, and DB-6 after ``0010`` has already
committed its nullable ``ADD COLUMN`` statements:

- ``ix_audit_logs_ns_ts`` on ``audit_logs (namespace, timestamp)``
- ``ix_audit_logs_action_ts`` on ``audit_logs (action, timestamp)``
- ``ix_audit_logs_actor_ts`` on ``audit_logs (actor_email, timestamp)``
- ``ix_webhooks_ns_active`` on ``webhooks (namespace, is_active)``
- ``ix_users_lower_external_id`` on ``users (lower(external_id))``

On PostgreSQL, every index is created with ``CREATE INDEX CONCURRENTLY IF NOT EXISTS`` inside
``op.get_context().autocommit_block()`` (using session-level advisory locking in
``migrations_runner.py`` and ``transaction_per_migration=True`` in ``env.py``), avoiding table
write locks across index builds and staying idempotent if an earlier run already created them.
On SQLite, standard ``CREATE INDEX IF NOT EXISTS`` is used.

Revision ID: 0011_scaling_indexes_concurrent
Revises: 0010_scaling_usage_leases
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_scaling_indexes_concurrent"
down_revision: str | Sequence[str] | None = "0010_scaling_usage_leases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_audit_logs_ns_ts", "audit_logs", ["namespace", "timestamp"]),
    ("ix_audit_logs_action_ts", "audit_logs", ["action", "timestamp"]),
    ("ix_audit_logs_actor_ts", "audit_logs", ["actor_email", "timestamp"]),
    ("ix_webhooks_ns_active", "webhooks", ["namespace", "is_active"]),
)


def _use_concurrent_pg() -> bool:
    ctx = op.get_context()
    if ctx.dialect.name != "postgresql":
        return False
    # Offline SQL rendering (as_sql=True) and standard online runs (non-transactional outer
    # connection with transaction_per_migration=True) use autocommit_block + CONCURRENTLY.
    return bool(ctx.as_sql or not getattr(ctx, "_in_external_transaction", False))


def upgrade() -> None:
    if _use_concurrent_pg():
        with op.get_context().autocommit_block():
            for name, table, cols in _INDEXES:
                op.create_index(name, table, cols, if_not_exists=True, postgresql_concurrently=True)
            op.create_index(
                "ix_users_lower_external_id",
                "users",
                [sa.text("lower(external_id)")],
                if_not_exists=True,
                postgresql_concurrently=True,
            )
    else:
        for name, table, cols in _INDEXES:
            op.create_index(name, table, cols, if_not_exists=True)
        op.create_index(
            "ix_users_lower_external_id",
            "users",
            [sa.text("lower(external_id)")],
            if_not_exists=True,
        )


def downgrade() -> None:
    if _use_concurrent_pg():
        with op.get_context().autocommit_block():
            op.drop_index(
                "ix_users_lower_external_id",
                table_name="users",
                if_exists=True,
                postgresql_concurrently=True,
            )
            for name, table, _cols in reversed(_INDEXES):
                op.drop_index(
                    name,
                    table_name=table,
                    if_exists=True,
                    postgresql_concurrently=True,
                )
    else:
        op.drop_index("ix_users_lower_external_id", table_name="users", if_exists=True)
        for name, table, _cols in reversed(_INDEXES):
            op.drop_index(name, table_name=table, if_exists=True)
