"""Programmatic Alembic migration runner integrated with async SQLAlchemy engines.

Also runnable on its own, e.g. as a Helm ``pre-upgrade`` Job with the gateway's DB environment
(``VOICEPLANE_DATABASE_URL`` and optional ``VOICEPLANE_DATABASE_PASSWORD``)::

    python -m voiceplane_gateway.migrations_runner

It exits 0 once the schema is at head and non-zero on failure. Gateway pods still run the same
(idempotent, advisory-locked) upgrade at startup, which is then a no-op.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_ADVISORY_LOCK_ID = 8472910421

logger = logging.getLogger("voiceplane_gateway.migrations")


def _build_alembic_config(connection: Connection) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["connection"] = connection
    return cfg


def _unknown_db_revisions(connection: Connection, cfg: Config) -> list[str]:
    """Return DB revisions stamped in ``alembic_version`` not present in local migrations (H-2)."""
    was_in_tx = connection.in_transaction()
    try:
        current_heads = MigrationContext.configure(connection).get_current_heads()
    finally:
        # Reading alembic_version triggers SQLAlchemy 2.0 autobegin; close that read-only
        # transaction so Alembic sees connection.in_transaction() == False (required for
        # transaction_per_migration + autocommit_block on PostgreSQL, M-3).
        if not was_in_tx and connection.in_transaction():
            connection.rollback()
    if not current_heads:
        return []
    script = ScriptDirectory.from_config(cfg)
    unknown: list[str] = []
    for rev in current_heads:
        try:
            if script.get_revision(rev) is None:
                unknown.append(rev)
        except CommandError:
            unknown.append(rev)
    return unknown


def _upgrade_sync(connection: Connection) -> None:
    cfg = _build_alembic_config(connection)
    unknown = _unknown_db_revisions(connection, cfg)
    if unknown:
        logger.warning(
            "Database is stamped at revision(s) %s not found in this release's migrations "
            "(assuming a newer additive schema from a rollout or rollback); skipping upgrade",
            ", ".join(unknown),
        )
        return
    command.upgrade(cfg, "head")


async def run_alembic_migrations(engine: AsyncEngine) -> None:
    """Apply all pending Alembic migrations using the provided AsyncEngine.

    Uses ``engine.connect()`` (not ``engine.begin()``) with a session-level PostgreSQL
    advisory lock so Alembic's ``transaction_per_migration=True`` and ``autocommit_block()``
    (for ``CREATE INDEX CONCURRENTLY``) run cleanly outside any outer transaction (M-3).
    """
    async with engine.connect() as conn:
        locked = False
        if engine.dialect.name == "postgresql":
            await conn.execute(text(f"SELECT pg_advisory_lock({_MIGRATION_ADVISORY_LOCK_ID})"))
            await conn.commit()
            locked = True
        try:
            await conn.run_sync(_upgrade_sync)
        finally:
            if locked:
                if conn.in_transaction():
                    await conn.rollback()
                await conn.execute(
                    text(f"SELECT pg_advisory_unlock({_MIGRATION_ADVISORY_LOCK_ID})")
                )
                await conn.commit()


async def migrate_database_url(database_url: str) -> None:
    """Upgrade the database at ``database_url`` to head with a short-lived engine."""
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    try:
        await run_alembic_migrations(engine)
    finally:
        await engine.dispose()


def main() -> int:
    """Entry point for ``python -m voiceplane_gateway.migrations_runner``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from voiceplane_gateway.config import GatewaySettings
    from voiceplane_gateway.db import resolve_database_url

    cfg = GatewaySettings()
    url = resolve_database_url(cfg.database_url, cfg.database_password)
    if ":memory:" in url:
        logger.error("Refusing to migrate an in-memory database; set VOICEPLANE_DATABASE_URL")
        return 2
    try:
        asyncio.run(migrate_database_url(url))
    except Exception:
        logger.exception("Database migration failed")
        return 1
    logger.info("Database schema is at head")
    return 0


if __name__ == "__main__":
    sys.exit(main())
