"""Programmatic Alembic migration runner integrated with async SQLAlchemy engines."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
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
    command.upgrade(cfg, "head")


async def run_alembic_migrations(engine: AsyncEngine) -> None:
    """Apply all pending Alembic migrations using the provided AsyncEngine."""
    async with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            await conn.execute(text("SELECT pg_advisory_xact_lock(8472910421)"))
        await conn.run_sync(_upgrade_sync)
