"""The gateway applies VOICEPLANE_DATABASE_PASSWORD to the database URL without URL-encoding."""

from __future__ import annotations

from sqlalchemy.engine import make_url
from voiceplane_gateway.db import resolve_database_url


def test_password_with_url_special_characters_is_applied_verbatim() -> None:
    password = "p@ss:w/rd?#%&"
    url = resolve_database_url(
        "postgresql+asyncpg://voiceplane@db.ns.svc.cluster.local:5432/voiceplane", password
    )
    parsed = make_url(url)
    assert parsed.password == password
    assert parsed.username == "voiceplane"
    assert parsed.host == "db.ns.svc.cluster.local"
    assert parsed.database == "voiceplane"


def test_password_in_url_wins_and_sqlite_is_untouched() -> None:
    url = "postgresql+asyncpg://u:inline@h/db"
    assert resolve_database_url(url, "other") == url
    sqlite = "sqlite+aiosqlite:////data/voiceplane.db"
    assert resolve_database_url(sqlite, "secret") == sqlite
    assert resolve_database_url("postgresql+asyncpg://u@h/db", "") == "postgresql+asyncpg://u@h/db"
