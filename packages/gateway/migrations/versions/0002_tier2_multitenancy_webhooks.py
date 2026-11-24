"""Tier 2 schema: multi-tenant projects, scoped namespaces, webhooks, and webhook deliveries.

Revision ID: 0002_tier2_multitenancy_webhooks
Revises: 0001_initial_schema
Create Date: 2026-11-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_tier2_multitenancy_webhooks"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("allowed_namespaces_json", sa.Text(), server_default='["*"]'),
    )
    op.add_column(
        "api_keys",
        sa.Column("allowed_namespaces_json", sa.Text(), server_default='["*"]'),
    )
    op.create_table(
        "projects",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(64), unique=True, index=True),
        sa.Column("namespace", sa.String(64), unique=True, index=True),
        sa.Column("description", sa.Text(), server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "webhooks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(128)),
        sa.Column("url", sa.Text()),
        sa.Column("secret", sa.String(128)),
        sa.Column("events_json", sa.Text(), server_default="[]"),
        sa.Column("namespace", sa.String(64), server_default="*"),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("webhook_id", sa.String(64), index=True),
        sa.Column("event_type", sa.String(64)),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("success", sa.Boolean(), server_default=sa.false()),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("webhook_deliveries")
    op.drop_table("webhooks")
    op.drop_table("projects")
    op.drop_column("api_keys", "allowed_namespaces_json")
    op.drop_column("users", "allowed_namespaces_json")
