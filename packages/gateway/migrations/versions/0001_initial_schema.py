"""Initial schema: sessions, users, api_keys, and audit_logs.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("session_id", sa.String(64), primary_key=True),
        sa.Column("agent_name", sa.String(128), index=True),
        sa.Column("namespace", sa.String(128), server_default="pipecat-agents"),
        sa.Column("pod_name", sa.String(256)),
        sa.Column("revision", sa.String(32)),
        sa.Column("transport", sa.String(32)),
        sa.Column("status", sa.String(32), index=True),
        sa.Column("exit_reason", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("metadata_json", sa.Text(), server_default="{}"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("email", sa.String(255), unique=True, index=True),
        sa.Column("name", sa.String(128)),
        sa.Column("role", sa.String(32), server_default="operator"),
        sa.Column("auth_provider", sa.String(32), server_default="local"),
        sa.Column("oauth_subject", sa.String(255), nullable=True),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(128)),
        sa.Column("key_type", sa.String(16), index=True),
        sa.Column("key_prefix", sa.String(32)),
        sa.Column("key_hash", sa.String(64), unique=True, index=True),
        sa.Column("role", sa.String(32), server_default="operator"),
        sa.Column("created_by", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("timestamp", sa.DateTime(timezone=True), index=True),
        sa.Column("actor_email", sa.String(255), index=True),
        sa.Column("actor_role", sa.String(32)),
        sa.Column("auth_type", sa.String(32)),
        sa.Column("action", sa.String(64), index=True),
        sa.Column("resource_type", sa.String(64), index=True),
        sa.Column("resource_id", sa.String(256), nullable=True),
        sa.Column("ip_address", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(32), server_default="success"),
        sa.Column("details_json", sa.Text(), server_default="{}"),
    )


def downgrade() -> None:
    op.drop_table("audit_logs")
    op.drop_table("api_keys")
    op.drop_table("users")
    op.drop_table("sessions")
