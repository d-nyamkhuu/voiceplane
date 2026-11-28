"""Scaling schema additions for the 2026-11-27 review (DB-1, DB-5, ERR-7; lock split M-3).

Additive only, so gateway pods of the previous release keep working during a rollout:

- ``org_usage_monthly``: per-organization monthly usage rollup that ``compute_org_usage`` reads
  instead of aggregating every session the org started this month (DB-1). Rows are seeded
  lazily from ``sessions`` and reconciled by the dedicated usage reconciliation loop, so rows
  that old pods did not maintain heal on their own.
- ``audit_logs.namespace`` (nullable) for tenant-scoped, filtered keyset reads (DB-5).
- ``webhook_deliveries.lease_token`` (nullable) that fences a delivery's lease (ERR-7).

This revision deliberately creates only the new table and nullable columns (which are instant
metadata-only operations on PostgreSQL 11+) under a bounded ``SET LOCAL lock_timeout = '10s'``
so it cannot stall live traffic. All five supporting indexes are built concurrently outside a
transaction in ``0011_scaling_indexes_concurrent`` (M-3).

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


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '10s'")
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


def downgrade() -> None:
    with op.batch_alter_table("webhook_deliveries") as batch:
        batch.drop_column("lease_token")
    with op.batch_alter_table("audit_logs") as batch:
        batch.drop_column("namespace")
    op.drop_table("org_usage_monthly")
