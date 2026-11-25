"""Add session_recordings table, composite session indexes, and durable webhook delivery fields.

Revision ID: 0005_recordings_and_indexes
Revises: 0004_api_key_owner
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_recordings_and_indexes"
down_revision: str | Sequence[str] | None = "0004_api_key_owner"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "session_recordings" not in existing_tables:
        op.create_table(
            "session_recordings",
            sa.Column("session_id", sa.String(length=128), primary_key=True),
            sa.Column("namespace", sa.String(length=128), nullable=False),
            sa.Column("agent_name", sa.String(length=128), nullable=False),
            sa.Column("content_type", sa.String(length=64), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("storage_uri", sa.String(length=1024), nullable=True),
            sa.Column("audio_blob", sa.LargeBinary(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_session_recordings_namespace", "session_recordings", ["namespace"]
        )

    session_indexes = {idx["name"] for idx in inspector.get_indexes("sessions")}
    if "ix_sessions_ns_started_at" not in session_indexes:
        op.create_index(
            "ix_sessions_ns_started_at", "sessions", ["namespace", "started_at"]
        )
    if "ix_sessions_ns_status" not in session_indexes:
        op.create_index("ix_sessions_ns_status", "sessions", ["namespace", "status"])

    wd_columns = {c["name"] for c in inspector.get_columns("webhook_deliveries")}
    missing_wd = {"attempts", "payload_json", "next_retry_at"} - wd_columns
    if missing_wd:
        with op.batch_alter_table("webhook_deliveries") as batch:
            if "attempts" in missing_wd:
                batch.add_column(
                    sa.Column(
                        "attempts", sa.Integer(), nullable=False, server_default="1"
                    )
                )
            if "payload_json" in missing_wd:
                batch.add_column(sa.Column("payload_json", sa.Text(), nullable=True))
            if "next_retry_at" in missing_wd:
                batch.add_column(
                    sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True)
                )


def downgrade() -> None:
    with op.batch_alter_table("webhook_deliveries") as batch:
        batch.drop_column("next_retry_at")
        batch.drop_column("payload_json")
        batch.drop_column("attempts")

    op.drop_index("ix_sessions_ns_status", table_name="sessions")
    op.drop_index("ix_sessions_ns_started_at", table_name="sessions")
    op.drop_index("ix_session_recordings_namespace", table_name="session_recordings")
    op.drop_table("session_recordings")
