"""Programmatic Alembic migration runner integrated with async SQLAlchemy engines."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _build_alembic_config(connection: Connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["connection"] = connection
    return cfg


def _upgrade_sync(connection: Connection) -> None:
    cfg = _build_alembic_config(connection)
    existing_tables = set(inspect(connection).get_table_names())
    # Seamlessly adopt pre-Alembic deployments created via Base.metadata.create_all
    if "sessions" in existing_tables and "alembic_version" not in existing_tables:
        # Stamp the last revision whose schema create_all produced, never "head", so later
        # migrations (e.g. 0004's api_keys.owner_user_id) still run on these databases.
        if {"agent_revisions", "org_quotas", "scim_tokens", "session_events"} <= existing_tables:
            command.stamp(cfg, "0003_session_timeline_events")
        elif {"agent_revisions", "org_quotas", "scim_tokens"} <= existing_tables:
            command.stamp(cfg, "0002_enterprise_revisions_quotas_scim")
        else:
            command.stamp(cfg, "0001_initial_schema")
    command.upgrade(cfg, "head")


async def run_alembic_migrations(engine: AsyncEngine) -> None:
    """Apply all pending Alembic migrations using the provided AsyncEngine."""
    async with engine.begin() as conn:
        await conn.run_sync(_upgrade_sync)
