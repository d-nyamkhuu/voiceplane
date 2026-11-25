"""Add missing lookup/retention indexes for users, sessions, recordings, and webhook deliveries.

Revision ID: 0007_indexes_and_retention
Revises: 0006_webhook_queue_index
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_indexes_and_retention"
down_revision: str | Sequence[str] | None = "0006_webhook_queue_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ensure_index(
    inspector: sa.Inspector, table: str, name: str, columns: list[str]
) -> None:
    existing = {idx["name"] for idx in inspector.get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, columns)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    _ensure_index(
        inspector, "users", "ix_users_provider_subject", ["auth_provider", "oauth_subject"]
    )
    _ensure_index(inspector, "sessions", "ix_sessions_started_at", ["started_at"])
    _ensure_index(
        inspector, "session_recordings", "ix_session_recordings_created_at", ["created_at"]
    )
    _ensure_index(
        inspector, "webhook_deliveries", "ix_webhook_deliveries_created_at", ["created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_created_at", table_name="webhook_deliveries")
    op.drop_index("ix_session_recordings_created_at", table_name="session_recordings")
    op.drop_index("ix_sessions_started_at", table_name="sessions")
    op.drop_index("ix_users_provider_subject", table_name="users")
