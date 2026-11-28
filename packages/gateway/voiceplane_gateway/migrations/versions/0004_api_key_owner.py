"""Bind API keys to the user account that owns them (security review 2026-11-24, A2).

Existing keys are backfilled from ``created_by`` (the creator's email at creation time). A key
whose creator email no longer matches any user, and that was not minted by a static env or dev
credential, belongs to an account that was already removed: it is revoked here, because the
point of the change is that a key does not outlive its creator's access.

Revision ID: 0004_api_key_owner
Revises: 0003_session_timeline_events
Create Date: 2026-11-24
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0004_api_key_owner"
down_revision: str | Sequence[str] | None = "0003_session_timeline_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Principal emails used by static env keys and the optional-mode dev principal. Keys they
# minted stay unowned (owned by whoever holds the static credential).
_STATIC_CREATOR_EMAILS = ("env@local", "admin@voiceplane.local", "dev@voiceplane.local")


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("api_keys")}
    # A pre-Alembic database built by create_all from current models already has the column.
    if "owner_user_id" not in columns:
        with op.batch_alter_table("api_keys") as batch:
            batch.add_column(sa.Column("owner_user_id", sa.String(length=64), nullable=True))
            batch.create_index("ix_api_keys_owner_user_id", ["owner_user_id"])

    bind.execute(
        sa.text(
            "UPDATE api_keys SET owner_user_id = "
            "(SELECT users.id FROM users WHERE users.email = lower(api_keys.created_by)) "
            "WHERE owner_user_id IS NULL AND created_by IS NOT NULL"
        )
    )
    static = ", ".join(f"'{e}'" for e in _STATIC_CREATOR_EMAILS)
    bind.execute(
        sa.text(
            "UPDATE api_keys SET revoked_at = :now "
            "WHERE owner_user_id IS NULL AND revoked_at IS NULL "
            f"AND (created_by IS NULL OR lower(created_by) NOT IN ({static}))"
        ).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True))),
        {"now": datetime.now(UTC)},
    )


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_index("ix_api_keys_owner_user_id")
        batch.drop_column("owner_user_id")
