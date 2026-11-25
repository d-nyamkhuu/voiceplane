"""Add composite index on webhook_deliveries(success, next_retry_at) for durable queue polling.

Revision ID: 0006_webhook_queue_index
Revises: 0005_recordings_and_indexes
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_webhook_queue_index"
down_revision: str | Sequence[str] | None = "0005_recordings_and_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    indexes = {idx["name"] for idx in inspector.get_indexes("webhook_deliveries")}
    if "ix_webhook_deliveries_pending" not in indexes:
        op.create_index(
            "ix_webhook_deliveries_pending",
            "webhook_deliveries",
            ["success", "next_retry_at"],
        )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_pending", table_name="webhook_deliveries")
