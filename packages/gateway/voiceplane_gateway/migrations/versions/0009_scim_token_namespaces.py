"""Scope SCIM bearer tokens to tenants (S9).

Existing tokens keep NULL, which means cluster-wide (their previous behaviour); new tokens are
created with an explicit namespace list.

Revision ID: 0009_scim_token_namespaces
Revises: 0008_unique_revision_and_event_numbers
Create Date: 2026-11-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_scim_token_namespaces"
down_revision: str | Sequence[str] | None = "0008_unique_revision_and_event_numbers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("scim_tokens") as batch:
        batch.add_column(sa.Column("allowed_namespaces_json", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("scim_tokens") as batch:
        batch.drop_column("allowed_namespaces_json")
