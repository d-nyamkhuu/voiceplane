"""Enterprise features: agent revisions, org usage quotas, SCIM tokens, and users.external_id.

Revision ID: 0002_enterprise_revisions_quotas_scim
Revises: 0001_initial_schema
Create Date: 2026-11-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_enterprise_revisions_quotas_scim"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("external_id", sa.String(length=255), nullable=True))
    op.create_index("ix_users_external_id", "users", ["external_id"])

    op.create_table(
        "agent_revisions",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("namespace", sa.String(length=128), nullable=False),
        sa.Column("agent_name", sa.String(length=128), nullable=False),
        sa.Column("revision", sa.String(length=32), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("spec_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("bot_code", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_rollback", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_revisions_namespace", "agent_revisions", ["namespace"])
    op.create_index("ix_agent_revisions_agent_name", "agent_revisions", ["agent_name"])
    op.create_index("ix_agent_revisions_revision", "agent_revisions", ["revision"])
    op.create_index(
        "ix_agent_revisions_ns_agent_num",
        "agent_revisions",
        ["namespace", "agent_name", "revision_number"],
    )

    op.create_table(
        "org_quotas",
        sa.Column("namespace", sa.String(length=128), primary_key=True),
        sa.Column("max_concurrent_sessions", sa.Integer(), nullable=True),
        sa.Column("max_monthly_minutes", sa.Integer(), nullable=True),
        sa.Column("max_monthly_sessions", sa.Integer(), nullable=True),
        sa.Column("max_agents", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "scim_tokens",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("token_prefix", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_scim_tokens_token_hash", "scim_tokens", ["token_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_scim_tokens_token_hash", table_name="scim_tokens")
    op.drop_table("scim_tokens")
    op.drop_table("org_quotas")
    op.drop_index("ix_agent_revisions_ns_agent_num", table_name="agent_revisions")
    op.drop_index("ix_agent_revisions_revision", table_name="agent_revisions")
    op.drop_index("ix_agent_revisions_agent_name", table_name="agent_revisions")
    op.drop_index("ix_agent_revisions_namespace", table_name="agent_revisions")
    op.drop_table("agent_revisions")
    op.drop_index("ix_users_external_id", table_name="users")
    op.drop_column("users", "external_id")
