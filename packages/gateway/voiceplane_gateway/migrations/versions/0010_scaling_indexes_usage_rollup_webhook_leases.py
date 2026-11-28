"""Scaling fixes for the 2026-11-27 review (DB-1, DB-2, DB-5, DB-6, ERR-7).

Additive only, so gateway pods of the previous release keep working during a rollout:

- ``org_usage_monthly``: per-organization monthly usage rollup that ``compute_org_usage`` reads
  instead of aggregating every session the org started this month (DB-1). Rows are seeded
  lazily from ``sessions`` and reconciled by the retention sweep, so rows that old pods did not
  maintain heal on their own.
- ``audit_logs.namespace`` (nullable) plus composite indexes for tenant-scoped, filtered keyset
  reads (DB-5).
- ``webhooks (namespace, is_active)`` index for the SQL namespace filter (DB-2).
- ``webhook_deliveries.lease_token`` (nullable) that fences a delivery's lease (ERR-7).
- ``users lower(external_id)`` expression index for SCIM ``externalId eq`` lookups (DB-6).

Every index uses IF NOT EXISTS: on a very large PostgreSQL ``audit_logs`` an operator can build
the index beforehand with ``CREATE INDEX CONCURRENTLY`` under the same name, and this migration
then skips it instead of holding a write lock for the whole build.

Revision ID: 0010_scaling_usage_leases
Revises: 0009_scim_token_namespaces
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_scaling_usage_leases"
down_revision: str | Sequence[str] | None = "0009_scim_token_namespaces"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_audit_logs_ns_ts", "audit_logs", ["namespace", "timestamp"]),
    ("ix_audit_logs_action_ts", "audit_logs", ["action", "timestamp"]),
    ("ix_audit_logs_actor_ts", "audit_logs", ["actor_email", "timestamp"]),
    ("ix_webhooks_ns_active", "webhooks", ["namespace", "is_active"]),
)


def upgrade() -> None:
    op.create_table(
        "org_usage_monthly",
        sa.Column("namespace", sa.String(128), primary_key=True),
        sa.Column("month", sa.String(7), primary_key=True),
        sa.Column("session_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("settled_ms", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    with op.batch_alter_table("audit_logs") as batch:
        batch.add_column(sa.Column("namespace", sa.String(128), nullable=True))
    with op.batch_alter_table("webhook_deliveries") as batch:
        batch.add_column(sa.Column("lease_token", sa.String(64), nullable=True))
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols, if_not_exists=True)
    op.create_index(
        "ix_users_lower_external_id",
        "users",
        [sa.text("lower(external_id)")],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_users_lower_external_id", table_name="users", if_exists=True)
    for name, table, _cols in reversed(_INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
    with op.batch_alter_table("webhook_deliveries") as batch:
        batch.drop_column("lease_token")
    with op.batch_alter_table("audit_logs") as batch:
        batch.drop_column("namespace")
    op.drop_table("org_usage_monthly")
