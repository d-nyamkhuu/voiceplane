"""Async SQLAlchemy store: session ledger, users, keys, audit log and call timelines.

Raw call audio is stored outside the OLTP database (filesystem volume or S3-compatible object
storage); ``session_recordings`` stores only metadata and ``storage_uri``. Call timelines
(``session_events``) can hold transcript text and tool payloads when an agent opts in
(``spec.observability.captureTranscripts`` / ``captureToolPayloads``); timelines, recordings,
and operational logs are pruned periodically according to configured retention policies.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import secrets
import uuid
import weakref
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    case,
    delete,
    event,
    func,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, defer, mapped_column
from voiceplane_common.auth import generate_api_key, hash_api_key, hash_password
from voiceplane_common.constants import DEFAULT_AGENTS_NAMESPACE, ROLE_LEVEL
from voiceplane_common.models import (
    AgentRevisionResponse,
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    AuditLogResponse,
    OrgUsageSummary,
    ProjectResponse,
    RevisionMetricsSummary,
    ScimTokenCreatedResponse,
    ScimTokenResponse,
    SessionAnalyticsResponse,
    SessionEventInput,
    SessionEventResponse,
    SessionRecordResponse,
    SessionTimelineResponse,
    SessionTimelineSummary,
    SessionTurnSummary,
    UserResponse,
    WebhookCreatedResponse,
    WebhookDeliveryResponse,
    WebhookResponse,
)


class Base(DeclarativeBase):
    pass


def _json_field(raw: str | None, default: Any, expected: type | None = None) -> Any:
    """Lenient read of a ``*_json`` text column: ``default`` when it is empty, invalid JSON
    or (with ``expected``) of the wrong type."""
    if not raw:
        return default
    try:
        data = json.loads(raw)
    except Exception:
        return default
    if expected is not None and not isinstance(data, expected):
        return default
    return data


def _parse_namespaces(raw: str | None) -> list[str]:
    # Fail closed on missing/corrupted namespace JSON (never expand to wildcard "*").
    vals = _json_field(raw, [], list)
    return [str(v) for v in vals]


def _as_utc(value: datetime) -> datetime:
    """SQLite hands back naive datetimes; every stored timestamp is UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    """Linearly interpolated percentile (0..100) over an already-sorted list of floats."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[f], 1)
    return round(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f), 1)


class SessionRow(Base):
    __tablename__ = "sessions"
    __table_args__ = (
        Index("ix_sessions_ns_started_at", "namespace", "started_at"),
        Index("ix_sessions_ns_status", "namespace", "status"),
        Index("ix_sessions_started_at", "started_at"),
    )

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_name: Mapped[str] = mapped_column(String(128), index=True)
    namespace: Mapped[str] = mapped_column(String(128), default=DEFAULT_AGENTS_NAMESPACE)
    pod_name: Mapped[str] = mapped_column(String(256))
    revision: Mapped[str] = mapped_column(String(32))
    transport: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), index=True, default="active")
    exit_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}")

    def to_response(self) -> SessionRecordResponse:
        meta = _json_field(self.metadata_json, {})
        return SessionRecordResponse(
            sessionId=self.session_id,
            agentName=self.agent_name,
            namespace=self.namespace,
            podName=self.pod_name,
            revision=self.revision,
            transport=self.transport,
            status=self.status,
            exitReason=self.exit_reason,
            startedAt=self.started_at,
            endedAt=self.ended_at,
            durationMs=self.duration_ms,
            metadata=meta,
        )


# Writers that take "max + 1" numbers retry on a unique-index collision with another replica.
_NUMBERING_ATTEMPTS = 8


async def _numbering_backoff(attempt: int) -> None:
    """Jittered back-off so two replicas racing for the next number do not collide in lockstep."""
    await asyncio.sleep(random.uniform(0, 0.01 * (attempt + 1)))  # noqa: S311 - not crypto


def _key_within_owner_scope(key: ApiKeyRow, owner: UserRow) -> bool:
    """A key may never carry more than its owner currently holds (A2)."""
    if not owner.is_active:
        return False
    if ROLE_LEVEL.get(key.role, 99) > ROLE_LEVEL.get(owner.role, 0):
        return False
    if owner.role == "system_admin":
        return True
    owner_ns = set(owner.parsed_namespaces())
    if "*" in owner_ns:
        return True
    key_ns = set(key.parsed_namespaces())
    return bool(key_ns) and "*" not in key_ns and key_ns <= owner_ns


async def _revoke_owner_keys(db: Any, owner_id: str, owner: UserRow | None) -> int:
    """Revoke the user's API keys that exceed their current access (all of them if the user is
    deleted or inactive). Called on every path that changes a user's role, scope or status."""
    res = await db.execute(
        select(ApiKeyRow).where(
            (ApiKeyRow.owner_user_id == owner_id) & ApiKeyRow.revoked_at.is_(None)
        )
    )
    now = datetime.now(UTC)
    revoked = 0
    for key in res.scalars().all():
        if owner is None or not _key_within_owner_scope(key, owner):
            key.revoked_at = now
            revoked += 1
    return revoked


async def _live_credential(db: Any, hash_column: Any, digest: str, now: datetime) -> Any:
    """The API key / SCIM token row with this hash, unless it is revoked or expired."""
    res = await db.execute(select(hash_column.class_).where(hash_column == digest))
    row = res.scalar_one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    if row.expires_at is not None and _as_utc(row.expires_at) < now:
        return None
    return row


_CREDENTIAL_TOUCH_DEBOUNCE = timedelta(seconds=60)


async def _touch_credential(db: Any, row: Any, now: datetime) -> Any:
    """Update ``last_used_at`` at most once per minute to avoid write-amplifying every API call."""
    prev = row.last_used_at
    if prev is None or (now - _as_utc(prev)) >= _CREDENTIAL_TOUCH_DEBOUNCE:
        row.last_used_at = now
        await db.commit()
    return row.to_response()


def resolve_database_url(database_url: str, password: str = "") -> str:
    """Return database_url with `password` set on it, unless the URL already carries one.

    The password is applied through SQLAlchemy's URL object, so it needs no percent-encoding.
    SQLite URLs (no credentials) are returned unchanged.
    """
    if not password or database_url.startswith("sqlite"):
        return database_url
    url = make_url(database_url)
    if url.password:
        return database_url
    return url.set(password=password).render_as_string(hide_password=False)


class SessionStore:
    """Async repository for session lifecycle metadata."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        is_sqlite = database_url.startswith("sqlite")
        engine_kwargs: dict[str, Any] = {"future": True, "pool_pre_ping": True}
        if not is_sqlite:
            engine_kwargs["pool_recycle"] = 1800
        self.engine: AsyncEngine = create_async_engine(database_url, **engine_kwargs)
        if is_sqlite and ":memory:" not in database_url:

            @event.listens_for(self.engine.sync_engine, "connect")
            def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA busy_timeout=5000;")
                cursor.execute("PRAGMA auto_vacuum=INCREMENTAL;")
                cursor.close()

        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def incremental_vacuum(self, pages: int = 200) -> None:
        """Reclaim freed SQLite pages on persistent DBs so the PVC does not grow indefinitely."""
        if not self.database_url.startswith("sqlite") or ":memory:" in self.database_url:
            return
        async with self.engine.begin() as conn:
            await conn.execute(text(f"PRAGMA incremental_vacuum({int(pages)});"))

    async def init_db(self) -> None:
        """Initialize or migrate schema (Alembic for persistent DBs, create_all for :memory:)."""
        if ":memory:" in self.database_url:
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            return

        from voiceplane_gateway.migrations_runner import run_alembic_migrations

        await run_alembic_migrations(self.engine)

    async def ping(self) -> bool:
        """Verify database connectivity for Kubernetes readiness probes."""
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True

    async def close(self) -> None:
        await self.engine.dispose()

    async def _insert(self, row: Any) -> Any:
        """Add ``row`` in its own transaction and return it refreshed."""
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
        return row

    async def create_session(
        self,
        session_id: str,
        agent_name: str,
        namespace: str,
        pod_name: str,
        revision: str,
        transport: str,
        metadata: dict[str, Any] | None = None,
    ) -> SessionRecordResponse:
        now = datetime.now(UTC)
        meta = dict(metadata or {})
        row = SessionRow(
            session_id=session_id,
            agent_name=agent_name,
            namespace=namespace,
            pod_name=pod_name,
            revision=revision,
            transport=transport,
            status="active",
            started_at=now,
            metadata_json=json.dumps(meta),
        )
        start_ev = SessionEventRow(
            id=str(uuid.uuid4()),
            session_id=session_id,
            seq=0,
            timestamp=now,
            offset_ms=0,
            duration_ms=None,
            turn_index=0,
            category="lifecycle",
            event_type="session.started",
            actor="system",
            title=f"Session started on {pod_name}",
            text=(
                f"Claimed {meta.get('claimType', 'warm')} pod ({transport}, "
                f"rev-{revision[:7]}, track={meta.get('releaseTrack', 'stable')})"
            ),
            status="ok",
            payload_json=json.dumps(
                {
                    "podName": pod_name,
                    "revision": revision,
                    "transport": transport,
                    "claimType": meta.get("claimType", "warm"),
                    "releaseTrack": meta.get("releaseTrack", "stable"),
                    "roomName": meta.get("roomName"),
                }
            ),
        )
        async with self.session_factory() as db:
            db.add(row)
            db.add(start_ev)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def complete_session(
        self,
        session_id: str,
        status: str = "completed",
        exit_reason: str | None = None,
        runner_metrics: dict[str, Any] | None = None,
    ) -> SessionRecordResponse | None:
        """Atomically move an *active* session to a final status.

        Returns the updated record, or ``None`` when the session does not exist or was
        already finished (so duplicate or stale completions are no-ops). Runner-supplied
        metrics are stored under their own ``runnerMetrics`` key and can never overwrite
        gateway-owned metadata such as ``roomName`` or ``egressIds``.
        """
        async with self.session_factory() as db:
            now = datetime.now(UTC)
            duration_ms = 0
            updated = False
            for _ in range(5):
                row = await db.get(SessionRow, session_id)
                if row is None or row.status != "active":
                    return None
                started = _as_utc(row.started_at)
                orig_meta_json = row.metadata_json
                metadata = json.loads(orig_meta_json or "{}")
                if runner_metrics:
                    metadata["runnerMetrics"] = runner_metrics
                duration_ms = max(0, int((now - started).total_seconds() * 1000))
                result = await db.execute(
                    update(SessionRow)
                    .where(
                        SessionRow.session_id == session_id,
                        SessionRow.status == "active",
                        SessionRow.metadata_json == orig_meta_json,
                    )
                    .values(
                        status=status,
                        exit_reason=exit_reason,
                        ended_at=now,
                        duration_ms=duration_ms,
                        metadata_json=json.dumps(metadata),
                    )
                    .execution_options(synchronize_session=False)
                )
                if (result.rowcount or 0) == 1:
                    updated = True
                    break
                await db.rollback()
                db.expire_all()
            if not updated:
                return None
            # The status change commits on its own: a seq collision on the completion event
            # (C2: a concurrent timeline flush from another replica) must never roll it back.
            await db.commit()

        ev_status = (
            "error"
            if status in ("error", "timeout")
            else ("cancelled" if status == "cancelled" else "ok")
        )
        async with self._key_lock(f"ev:{session_id}"):
            for attempt in range(_NUMBERING_ATTEMPTS):
                try:
                    async with self.session_factory() as db:
                        max_seq_val, max_offset_val = (
                            await db.execute(
                                select(
                                    func.max(SessionEventRow.seq),
                                    func.max(SessionEventRow.offset_ms),
                                ).where(SessionEventRow.session_id == session_id)
                            )
                        ).one()
                        db.add(
                            SessionEventRow(
                                id=str(uuid.uuid4()),
                                session_id=session_id,
                                seq=int(max_seq_val or 0) + 1,
                                timestamp=now,
                                offset_ms=max(duration_ms, int(max_offset_val or 0)),
                                duration_ms=None,
                                turn_index=None,
                                category="error" if status in ("error", "timeout") else "lifecycle",
                                event_type=f"session.{status}",
                                actor="system",
                                title=f"Session {status}",
                                text=exit_reason
                                or f"Session ended ({status}) after {duration_ms / 1000:.1f}s",
                                status=ev_status,
                                payload_json=json.dumps(
                                    {
                                        "status": status,
                                        "exitReason": exit_reason,
                                        "durationMs": duration_ms,
                                    }
                                ),
                            )
                        )
                        await db.commit()
                    break
                except IntegrityError:
                    if attempt == _NUMBERING_ATTEMPTS - 1:
                        raise
                    await _numbering_backoff(attempt)
        return await self.get_session(session_id)

    async def get_session(self, session_id: str) -> SessionRecordResponse | None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            return row.to_response() if row else None

    async def update_session_metadata(
        self, session_id: str, extra_metadata: dict[str, Any]
    ) -> None:
        async with self.session_factory() as db:
            for _ in range(5):
                row = await db.get(SessionRow, session_id)
                if row is None:
                    return
                orig_json = row.metadata_json
                existing = json.loads(orig_json or "{}")
                existing.update(extra_metadata)
                res = await db.execute(
                    update(SessionRow)
                    .where(
                        SessionRow.session_id == session_id,
                        SessionRow.metadata_json == orig_json,
                    )
                    .values(metadata_json=json.dumps(existing))
                    .execution_options(synchronize_session=False)
                )
                if (res.rowcount or 0) == 1:
                    await db.commit()
                    return
                await db.rollback()
                db.expire_all()

    async def update_session_pod(
        self,
        session_id: str,
        pod_name: str,
        revision: str,
        *,
        claim_type: str | None = None,
    ) -> None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            if row is None:
                return
            row.pod_name = pod_name
            row.revision = revision
            if claim_type is not None:
                existing = json.loads(row.metadata_json or "{}")
                existing["claimType"] = claim_type
                row.metadata_json = json.dumps(existing)
            await db.commit()

    async def delete_session(self, session_id: str) -> bool:
        """Delete an aborted pre-activation session row and its initial timeline event."""
        async with self.session_factory() as db:
            await db.execute(
                delete(SessionEventRow).where(SessionEventRow.session_id == session_id)
            )
            res = await db.execute(delete(SessionRow).where(SessionRow.session_id == session_id))
            await db.commit()
            return int(res.rowcount or 0) > 0

    async def list_sessions(
        self,
        agent_name: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        namespaces: list[str] | None = None,
        limit: int = 100,
    ) -> list[SessionRecordResponse]:
        stmt = select(SessionRow).order_by(SessionRow.started_at.desc()).limit(limit)
        if agent_name:
            stmt = stmt.where(SessionRow.agent_name == agent_name)
        if status:
            stmt = stmt.where(SessionRow.status == status)
        if namespace and namespace != "*":
            stmt = stmt.where(SessionRow.namespace == namespace)
        elif namespaces is not None:
            stmt = stmt.where(SessionRow.namespace.in_(namespaces))
        async with self.session_factory() as db:
            result = await db.execute(stmt)
            return [r.to_response() for r in result.scalars().all()]

    async def count_sessions(self, namespace: str | None = None) -> tuple[int, int]:
        """Return (active_sessions, total_sessions)."""
        async with self.session_factory() as db:
            total_stmt = select(func.count(SessionRow.session_id))
            active_stmt = select(func.count(SessionRow.session_id)).where(
                SessionRow.status == "active"
            )
            if namespace and namespace != "*":
                total_stmt = total_stmt.where(SessionRow.namespace == namespace)
                active_stmt = active_stmt.where(SessionRow.namespace == namespace)
            total = (await db.execute(total_stmt)).scalar_one()
            active = (await db.execute(active_stmt)).scalar_one()
            return int(active), int(total)

    # ---------- Users & RBAC ----------

    async def ensure_bootstrap_admin(
        self, email: str, password: str, name: str = "Cluster Admin"
    ) -> UserResponse | None:
        if not email or not password:
            return None
        async with self.session_factory() as db:
            count = (await db.execute(select(func.count(UserRow.id)))).scalar_one()
            if count > 0:
                return None
            pw_hash = await asyncio.to_thread(hash_password, password)
            row = UserRow(
                id=str(uuid.uuid4()),
                email=email.strip().lower(),
                name=name,
                role="system_admin",
                auth_provider="local",
                password_hash=pw_hash,
                allowed_namespaces_json=json.dumps(["*"]),
                is_active=True,
                created_at=datetime.now(UTC),
            )
            db.add(row)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return None
            await db.refresh(row)
            return row.to_response()

    async def list_users(self) -> list[UserResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(UserRow).order_by(UserRow.created_at.asc()))
            return [r.to_response() for r in res.scalars().all()]

    async def list_users_paginated(
        self,
        *,
        email: str | None = None,
        external_id: str | None = None,
        auth_providers: tuple[str, ...] | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[list[UserResponse], int]:
        """SQL-filtered and paginated user listing (avoids full-table loads in SCIM)."""
        filters = []
        if auth_providers is not None:
            filters.append(UserRow.auth_provider.in_(auth_providers))
        if email is not None:
            filters.append(func.lower(UserRow.email) == email.strip().lower())
        if external_id is not None:
            filters.append(
                func.lower(func.coalesce(UserRow.external_id, ""))
                == external_id.strip().lower()
            )
        async with self.session_factory() as db:
            count_stmt = select(func.count(UserRow.id)).where(*filters)
            total = int((await db.execute(count_stmt)).scalar_one() or 0)
            page_stmt = (
                select(UserRow)
                .where(*filters)
                .order_by(UserRow.created_at.asc())
                .offset(max(0, offset))
                .limit(max(1, limit))
            )
            rows = (await db.execute(page_stmt)).scalars().all()
            return [r.to_response() for r in rows], total

    async def get_user_by_id(self, user_id: str) -> UserRow | None:
        async with self.session_factory() as db:
            return await db.get(UserRow, user_id)

    async def get_user_by_email(self, email: str) -> UserRow | None:
        async with self.session_factory() as db:
            res = await db.execute(
                select(UserRow).where(UserRow.email == email.strip().lower())
            )
            return res.scalar_one_or_none()

    async def create_user(
        self,
        email: str,
        name: str,
        role: str = "operator",
        password: str | None = None,
        auth_provider: str = "local",
        oauth_subject: str | None = None,
        allowed_namespaces: list[str] | None = None,
    ) -> UserResponse:
        pw_hash = await asyncio.to_thread(hash_password, password) if password else None
        resolved_ns = (
            list(allowed_namespaces)
            if allowed_namespaces is not None
            else (["*"] if role == "system_admin" else [])
        )
        row = UserRow(
            id=str(uuid.uuid4()),
            email=email.strip().lower(),
            name=name.strip() or email.split("@", 1)[0],
            role=role,
            auth_provider=auth_provider,
            oauth_subject=oauth_subject,
            password_hash=pw_hash,
            allowed_namespaces_json=json.dumps(resolved_ns),
            is_active=True,
            created_at=datetime.now(UTC),
        )
        return (await self._insert(row)).to_response()

    async def upsert_federated_user(
        self,
        *,
        provider: str,
        email: str,
        name: str,
        subject: str,
        link_scim: bool = False,
        default_role: str = "viewer",
        synced_role: str | None = None,
        allowed_namespaces: list[str] | None = None,
        default_namespace: str = DEFAULT_AGENTS_NAMESPACE,
        sync_role: bool = False,
        sync_namespaces: bool = False,
        admin_emails: list[str] | None = None,
    ) -> UserResponse:
        """Create or update an SSO user (``provider`` is ``oauth2`` or ``saml``).

        Returning users are matched ONLY by their immutable subject within ``provider`` (L5).
        An email already used by another account is never linked or taken over, except that
        with ``link_scim`` a pre-provisioned SCIM user without a subject is bound on first login.
        """
        norm_email = email.strip().lower()
        if not subject:
            label = "OAuth2" if provider == "oauth2" else "SAML"
            raise ValueError(f"{label} identity has no subject")
        providers = (provider, "scim") if link_scim else (provider,)
        async with self.session_factory() as db:
            res = await db.execute(
                select(UserRow).where(
                    UserRow.auth_provider.in_(providers), UserRow.oauth_subject == subject
                )
            )
            row = res.scalar_one_or_none()
            if row is None:
                em_res = await db.execute(select(UserRow).where(UserRow.email == norm_email))
                existing = em_res.scalar_one_or_none()
                if existing is not None:
                    # Never hijack a local account or one bound to another identity.
                    scim_unbound = existing.auth_provider == "scim" and not existing.oauth_subject
                    if link_scim and scim_unbound:
                        row = existing
                        row.oauth_subject = subject
                    else:
                        raise ValueError(
                            "An account already exists with this email; it cannot be linked to a "
                            "different identity automatically"
                        )

            now = datetime.now(UTC)
            if row is None:
                # Never "first user becomes system_admin" (H3): only configured admin identities.
                is_admin = norm_email in {e.lower() for e in (admin_emails or [])}
                role = "system_admin" if is_admin else (synced_role or default_role)
                resolved_ns = (
                    ["*"]
                    if role == "system_admin"
                    else (allowed_namespaces if allowed_namespaces else [default_namespace])
                )
                row = UserRow(
                    id=str(uuid.uuid4()),
                    email=norm_email,
                    name=name.strip() or norm_email.split("@", 1)[0],
                    role=role,
                    auth_provider=provider,
                    oauth_subject=subject,
                    allowed_namespaces_json=json.dumps(resolved_ns),
                    is_active=True,
                    created_at=now,
                    last_login_at=now,
                )
                db.add(row)
            else:
                if row.email != norm_email:
                    clash = await db.execute(
                        select(UserRow).where(
                            (UserRow.email == norm_email) & (UserRow.id != row.id)
                        )
                    )
                    if clash.scalar_one_or_none() is not None:
                        raise ValueError("Another account already uses this email")
                    row.email = norm_email
                if name.strip():
                    row.name = name.strip()
                previous_role = row.role
                if sync_role:
                    row.role = synced_role or default_role
                elif synced_role:
                    row.role = synced_role
                if sync_namespaces:
                    resolved_ns = (
                        ["*"]
                        if row.role == "system_admin"
                        else (allowed_namespaces if allowed_namespaces else [default_namespace])
                    )
                    row.allowed_namespaces_json = json.dumps(resolved_ns)
                elif allowed_namespaces:
                    row.allowed_namespaces_json = json.dumps(allowed_namespaces)
                if (
                    row.role != previous_role
                    and row.role != "system_admin"
                    and "*" in row.parsed_namespaces()
                ):
                    # SSO demoted a system_admin but no namespace mapping replaced its scope
                    # (S2): never leave the cluster-wide '*' behind on a lower role.
                    row.allowed_namespaces_json = json.dumps(
                        [ns for ns in (allowed_namespaces or []) if ns != "*"]
                        or [default_namespace]
                    )
                row.last_login_at = now
                await _revoke_owner_keys(db, row.id, row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def touch_user_login(self, user_id: str) -> None:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is not None:
                row.last_login_at = datetime.now(UTC)
                await db.commit()

    async def update_user(
        self,
        user_id: str,
        name: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        password: str | None = None,
        allowed_namespaces: list[str] | None = None,
    ) -> UserResponse | None:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return None
            if name is not None:
                row.name = name
            if role is not None:
                row.role = role
            if allowed_namespaces is not None:
                row.allowed_namespaces_json = json.dumps(allowed_namespaces)
            if is_active is not None:
                row.is_active = is_active
            if password is not None:
                row.password_hash = await asyncio.to_thread(hash_password, password)
            await _revoke_owner_keys(db, row.id, row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def delete_user(self, user_id: str) -> bool:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return False
            await _revoke_owner_keys(db, row.id, None)
            await db.delete(row)
            await db.commit()
            return True

    # ---------- API Keys CRUD ----------

    async def create_api_key(
        self,
        name: str,
        key_type: str = "public",
        role: str = "operator",
        created_by: str | None = None,
        expires_in_days: int | None = None,
        allowed_namespaces: list[str] | None = None,
        owner_user_id: str | None = None,
    ) -> ApiKeyCreatedResponse:
        plaintext, prefix, key_hash = generate_api_key(key_type)
        now = datetime.now(UTC)
        expires_at = now + timedelta(days=expires_in_days) if expires_in_days else None
        resolved_ns = (
            list(allowed_namespaces)
            if allowed_namespaces is not None
            else (["*"] if role == "system_admin" else [])
        )
        row = ApiKeyRow(
            id=str(uuid.uuid4()),
            name=name.strip(),
            key_type=key_type,
            key_prefix=prefix,
            key_hash=key_hash,
            role=role,
            allowed_namespaces_json=json.dumps(resolved_ns),
            created_by=created_by,
            owner_user_id=owner_user_id,
            created_at=now,
            expires_at=expires_at,
        )
        async with self.session_factory() as db:
            if owner_user_id is not None:
                owner = await db.get(UserRow, owner_user_id)
                if owner is None or not _key_within_owner_scope(row, owner):
                    raise ValueError("An API key cannot exceed its owner's current access")
            db.add(row)
            await db.commit()
            await db.refresh(row)
            base = row.to_response()
            return ApiKeyCreatedResponse(**base.model_dump(), key=plaintext)

    async def list_api_keys(self, include_revoked: bool = True) -> list[ApiKeyResponse]:
        stmt = select(ApiKeyRow).order_by(ApiKeyRow.created_at.desc())
        if not include_revoked:
            stmt = stmt.where(ApiKeyRow.revoked_at.is_(None))
        async with self.session_factory() as db:
            res = await db.execute(stmt)
            return [r.to_response() for r in res.scalars().all()]

    async def verify_api_key(
        self, plaintext_key: str, allowed_types: tuple[str, ...]
    ) -> ApiKeyResponse | None:
        now = datetime.now(UTC)
        async with self.session_factory() as db:
            row = await _live_credential(
                db, ApiKeyRow.key_hash, hash_api_key(plaintext_key), now
            )
            if row is None or row.key_type not in allowed_types:
                return None
            if row.owner_user_id is not None:
                # A2: a key never outlives, or out-ranks, the user it was issued to. This also
                # covers role/scope changes made by paths that bypass update_user (OAuth/SAML).
                owner = await db.get(UserRow, row.owner_user_id)
                if owner is None or not _key_within_owner_scope(row, owner):
                    row.revoked_at = now
                    await db.commit()
                    return None
            return await _touch_credential(db, row, now)

    async def has_active_keys(self, key_type: str | None = None) -> bool:
        now = datetime.now(UTC)
        stmt = select(func.count(ApiKeyRow.id)).where(
            ApiKeyRow.revoked_at.is_(None),
            ApiKeyRow.expires_at.is_(None) | (ApiKeyRow.expires_at > now),
        )
        if key_type:
            stmt = stmt.where(ApiKeyRow.key_type == key_type)
        async with self.session_factory() as db:
            return int((await db.execute(stmt)).scalar_one()) > 0

    async def get_api_key(self, key_id: str) -> ApiKeyResponse | None:
        async with self.session_factory() as db:
            row = await db.get(ApiKeyRow, key_id)
            return row.to_response() if row else None

    async def revoke_api_key(self, key_id: str) -> ApiKeyResponse | None:
        async with self.session_factory() as db:
            row = await db.get(ApiKeyRow, key_id)
            if row is None:
                return None
            if row.revoked_at is None:
                row.revoked_at = datetime.now(UTC)
                await db.commit()
                await db.refresh(row)
            return row.to_response()

    # ---------- Immutable Audit Logs ----------

    async def append_audit_log(
        self,
        actor_email: str,
        actor_role: str,
        auth_type: str,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        ip_address: str | None = None,
        outcome: str = "success",
        details: dict[str, Any] | None = None,
    ) -> AuditLogResponse:
        row = AuditLogRow(
            id=str(uuid.uuid4()),
            timestamp=datetime.now(UTC),
            actor_email=actor_email,
            actor_role=actor_role,
            auth_type=auth_type,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            ip_address=ip_address,
            outcome=outcome,
            details_json=json.dumps(details or {}),
        )
        return (await self._insert(row)).to_response()

    async def list_audit_logs(
        self,
        action: str | None = None,
        actor_email: str | None = None,
        resource_type: str | None = None,
        limit: int = 200,
    ) -> list[AuditLogResponse]:
        stmt = select(AuditLogRow).order_by(AuditLogRow.timestamp.desc()).limit(limit)
        if action:
            stmt = stmt.where(AuditLogRow.action == action)
        if actor_email:
            stmt = stmt.where(AuditLogRow.actor_email == actor_email)
        if resource_type:
            stmt = stmt.where(AuditLogRow.resource_type == resource_type)
        async with self.session_factory() as db:
            res = await db.execute(stmt)
            return [r.to_response() for r in res.scalars().all()]

    # ---------- Multi-Tenant Projects ----------

    async def create_project(
        self, name: str, namespace: str, description: str = ""
    ) -> ProjectResponse:
        row = ProjectRow(
            id=str(uuid.uuid4()),
            name=name,
            namespace=namespace,
            description=description,
            created_at=datetime.now(UTC),
        )
        return (await self._insert(row)).to_response()

    async def list_projects(self) -> list[ProjectResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(ProjectRow).order_by(ProjectRow.created_at.asc()))
            return [r.to_response() for r in res.scalars().all()]

    async def get_project(self, project_id: str) -> ProjectResponse | None:
        async with self.session_factory() as db:
            row = await db.get(ProjectRow, project_id)
            return row.to_response() if row else None

    async def get_project_by_org(self, org: str) -> ProjectResponse | None:
        """Resolve an organization slug/name OR Kubernetes namespace to a Project record."""
        async with self.session_factory() as db:
            res = await db.execute(
                select(ProjectRow).where((ProjectRow.name == org) | (ProjectRow.namespace == org))
            )
            row = res.scalar_one_or_none()
            return row.to_response() if row else None

    async def list_namespace_recording_uris(self, namespace: str) -> list[str]:
        """External object-store URIs of every recording stored for ``namespace``."""
        async with self.session_factory() as db:
            res = await db.execute(
                select(SessionRecordingRow.storage_uri).where(
                    SessionRecordingRow.namespace == namespace,
                    SessionRecordingRow.storage_uri.is_not(None),
                )
            )
            return [str(u) for u in res.scalars().all() if u]

    async def delete_project(self, project_id: str) -> bool:
        """Delete a project, revoke every grant tied to its namespace (M12) and purge its data.

        Users and API keys lose that namespace from their scope (a key left with no scope is
        revoked), and webhooks bound to it are deleted, so access cannot survive deletion or
        carry over to a future project that reuses the namespace name. The tenant's sessions,
        timelines, recordings, agent revisions and webhook deliveries are purged too (S3), so a
        later project given the same namespace starts empty. Audit logs are kept on purpose.
        External recording objects must be deleted by the caller first
        (:meth:`list_namespace_recording_uris`).
        """
        async with self.session_factory() as db:
            row = await db.get(ProjectRow, project_id)
            if row is None:
                return False
            namespace = row.namespace
            now = datetime.now(UTC)
            ns_sessions = select(SessionRow.session_id).where(SessionRow.namespace == namespace)
            await db.execute(
                delete(SessionEventRow).where(SessionEventRow.session_id.in_(ns_sessions))
            )
            await db.execute(
                delete(SessionRecordingRow).where(
                    (SessionRecordingRow.namespace == namespace)
                    | SessionRecordingRow.session_id.in_(ns_sessions)
                )
            )
            await db.execute(delete(SessionRow).where(SessionRow.namespace == namespace))
            await db.execute(
                delete(AgentRevisionRow).where(AgentRevisionRow.namespace == namespace)
            )
            ns_hooks = select(WebhookRow.id).where(WebhookRow.namespace == namespace)
            await db.execute(
                delete(WebhookDeliveryRow).where(WebhookDeliveryRow.webhook_id.in_(ns_hooks))
            )
            for user in (await db.execute(select(UserRow))).scalars().all():
                scopes = json.loads(user.allowed_namespaces_json or "[]")
                if namespace in scopes:
                    user.allowed_namespaces_json = json.dumps(
                        [ns for ns in scopes if ns != namespace]
                    )
            for key in (await db.execute(select(ApiKeyRow))).scalars().all():
                scopes = json.loads(key.allowed_namespaces_json or "[]")
                if namespace in scopes:
                    remaining = [ns for ns in scopes if ns != namespace]
                    key.allowed_namespaces_json = json.dumps(remaining)
                    if not remaining and key.revoked_at is None:
                        key.revoked_at = now
            for hook in (
                await db.execute(select(WebhookRow).where(WebhookRow.namespace == namespace))
            ).scalars().all():
                await db.delete(hook)
            quota = await db.get(OrgQuotaRow, namespace)
            if quota is not None:
                await db.delete(quota)
            await db.delete(row)
            await db.commit()
            return True

    async def is_registered_namespace(self, namespace: str) -> bool:
        async with self.session_factory() as db:
            res = await db.execute(select(ProjectRow.id).where(ProjectRow.namespace == namespace))
            return res.first() is not None

    # ---------- Signed Outbound Webhooks ----------

    async def create_webhook(
        self,
        name: str,
        url: str,
        events: list[str],
        namespace: str = "*",
        secret: str | None = None,
    ) -> WebhookCreatedResponse:
        signing_secret = secret or f"whsec_{secrets.token_hex(24)}"
        row = WebhookRow(
            id=str(uuid.uuid4()),
            name=name.strip(),
            url=url.strip(),
            secret=signing_secret,
            events_json=json.dumps(events),
            namespace=namespace,
            is_active=True,
            created_at=datetime.now(UTC),
        )
        base = (await self._insert(row)).to_response()
        return WebhookCreatedResponse(**base.model_dump(), secret=signing_secret)

    async def list_webhooks(self) -> list[WebhookResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(WebhookRow).order_by(WebhookRow.created_at.desc()))
            return [r.to_response() for r in res.scalars().all()]

    async def get_webhook(self, webhook_id: str) -> WebhookRow | None:
        async with self.session_factory() as db:
            return await db.get(WebhookRow, webhook_id)

    async def list_matching_webhooks(
        self, event_type: str, namespace: str = "*"
    ) -> list[WebhookRow]:
        async with self.session_factory() as db:
            res = await db.execute(select(WebhookRow).where(WebhookRow.is_active.is_(True)))
            matched: list[WebhookRow] = []
            for row in res.scalars().all():
                events = json.loads(row.events_json or "[]")
                ns_ok = row.namespace == "*" or (
                    namespace != "*" and row.namespace == namespace
                )
                if ns_ok and ("*" in events or event_type in events):
                    matched.append(row)
            return matched

    async def delete_webhook(self, webhook_id: str) -> bool:
        async with self.session_factory() as db:
            row = await db.get(WebhookRow, webhook_id)
            if row is None:
                return False
            await db.execute(
                delete(WebhookDeliveryRow).where(WebhookDeliveryRow.webhook_id == webhook_id)
            )
            await db.delete(row)
            await db.commit()
            return True

    async def record_webhook_delivery(
        self,
        webhook_id: str,
        event_type: str,
        status_code: int | None,
        success: bool,
        error: str | None = None,
        *,
        attempts: int = 1,
        payload_json: str | None = None,
        next_retry_at: datetime | None = None,
    ) -> WebhookDeliveryResponse:
        row = WebhookDeliveryRow(
            id=str(uuid.uuid4()),
            webhook_id=webhook_id,
            event_type=event_type,
            status_code=status_code,
            success=success,
            error=error,
            attempts=attempts,
            payload_json=payload_json,
            next_retry_at=next_retry_at,
            created_at=datetime.now(UTC),
        )
        return (await self._insert(row)).to_response()

    async def get_webhook_delivery(self, delivery_id: str) -> WebhookDeliveryRow | None:
        async with self.session_factory() as db:
            return await db.get(WebhookDeliveryRow, delivery_id)

    async def update_webhook_delivery(
        self,
        delivery_id: str,
        *,
        status_code: int | None,
        success: bool,
        error: str | None = None,
        attempts: int | None = None,
        next_retry_at: datetime | None = None,
    ) -> WebhookDeliveryResponse | None:
        async with self.session_factory() as db:
            row = await db.get(WebhookDeliveryRow, delivery_id)
            if row is None:
                return None
            row.status_code = status_code
            row.success = success
            row.error = error
            if attempts is not None:
                row.attempts = attempts
            row.next_retry_at = next_retry_at
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def enqueue_webhook_deliveries(
        self,
        items: list[tuple[str, str, str]],
        *,
        now: datetime | None = None,
    ) -> list[str]:
        """Durably persist pending webhook deliveries in one transaction."""
        if not items:
            return []
        ts = now or datetime.now(UTC)
        rows = [
            WebhookDeliveryRow(
                id=str(uuid.uuid4()),
                webhook_id=webhook_id,
                event_type=event_type,
                status_code=None,
                success=False,
                error=None,
                attempts=0,
                payload_json=payload_json,
                next_retry_at=ts,
                created_at=ts,
            )
            for webhook_id, event_type, payload_json in items
        ]
        async with self.session_factory() as db:
            db.add_all(rows)
            await db.commit()
        return [r.id for r in rows]

    async def claim_due_webhook_deliveries(
        self,
        *,
        limit: int = 10,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> list[tuple[WebhookDeliveryRow, WebhookRow | None]]:
        """Atomically claim up to ``limit`` due webhook deliveries by extending their lease.

        PostgreSQL uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so multiple replicas never claim
        the same delivery. SQLite uses an atomic conditional ``UPDATE`` per candidate row.
        """
        ts = now or datetime.now(UTC)
        lease_until = ts + timedelta(seconds=max(1, lease_seconds))
        is_sqlite = self.database_url.startswith("sqlite")
        claimed_rows: list[WebhookDeliveryRow] = []

        async with self.session_factory() as db:
            if not is_sqlite:
                stmt = (
                    select(WebhookDeliveryRow)
                    .where(
                        WebhookDeliveryRow.success.is_(False),
                        WebhookDeliveryRow.next_retry_at.is_not(None),
                        WebhookDeliveryRow.next_retry_at <= ts,
                    )
                    .order_by(WebhookDeliveryRow.next_retry_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                res = await db.execute(stmt)
                claimed_rows = list(res.scalars().all())
                for row in claimed_rows:
                    row.next_retry_at = lease_until
                if claimed_rows:
                    await db.commit()
            else:
                cand_stmt = (
                    select(WebhookDeliveryRow.id)
                    .where(
                        WebhookDeliveryRow.success.is_(False),
                        WebhookDeliveryRow.next_retry_at.is_not(None),
                        WebhookDeliveryRow.next_retry_at <= ts,
                    )
                    .order_by(WebhookDeliveryRow.next_retry_at.asc())
                    .limit(limit)
                )
                cand_ids = list((await db.execute(cand_stmt)).scalars().all())
                claimed_ids: list[str] = []
                for cid in cand_ids:
                    upd = await db.execute(
                        update(WebhookDeliveryRow)
                        .where(
                            WebhookDeliveryRow.id == cid,
                            WebhookDeliveryRow.success.is_(False),
                            WebhookDeliveryRow.next_retry_at.is_not(None),
                            WebhookDeliveryRow.next_retry_at <= ts,
                        )
                        .values(next_retry_at=lease_until)
                        .execution_options(synchronize_session=False)
                    )
                    if (upd.rowcount or 0) == 1:
                        claimed_ids.append(cid)
                if claimed_ids:
                    await db.commit()
                    fetched = await db.execute(
                        select(WebhookDeliveryRow)
                        .where(WebhookDeliveryRow.id.in_(claimed_ids))
                        .order_by(WebhookDeliveryRow.created_at.asc())
                    )
                    claimed_rows = list(fetched.scalars().all())

            if not claimed_rows:
                return []

            hook_ids = list({r.webhook_id for r in claimed_rows})
            hooks_res = await db.execute(select(WebhookRow).where(WebhookRow.id.in_(hook_ids)))
            hooks_by_id = {h.id: h for h in hooks_res.scalars().all()}
            return [(row, hooks_by_id.get(row.webhook_id)) for row in claimed_rows]

    async def list_webhook_deliveries(
        self, webhook_id: str, limit: int = 50
    ) -> list[WebhookDeliveryResponse]:
        stmt = (
            select(WebhookDeliveryRow)
            .where(WebhookDeliveryRow.webhook_id == webhook_id)
            .order_by(WebhookDeliveryRow.created_at.desc())
            .limit(limit)
        )
        async with self.session_factory() as db:
            res = await db.execute(stmt)
            return [r.to_response() for r in res.scalars().all()]

    # ---------- Session Latency & Usage Analytics ----------

    async def compute_session_analytics(
        self,
        namespace: str | None = None,
        namespaces: list[str] | None = None,
    ) -> SessionAnalyticsResponse:
        if namespaces is not None and not namespaces and not namespace:
            return SessionAnalyticsResponse(
                totalSessions=0,
                activeSessions=0,
                completedSessions=0,
                errorSessions=0,
                avgDurationMs=0.0,
            )

        agg_stmt = select(
            func.count(SessionRow.session_id),
            func.coalesce(func.sum(case((SessionRow.status == "active", 1), else_=0)), 0),
            func.coalesce(func.sum(case((SessionRow.status == "completed", 1), else_=0)), 0),
            func.coalesce(func.sum(case((SessionRow.status == "error", 1), else_=0)), 0),
            func.avg(SessionRow.duration_ms),
        )
        meta_stmt = (
            select(SessionRow.metadata_json)
            .where(
                SessionRow.metadata_json.is_not(None),
                SessionRow.metadata_json != "{}",
                SessionRow.metadata_json != "",
            )
            .order_by(SessionRow.started_at.desc())
            .limit(5000)
        )
        if namespace and namespace != "*":
            agg_stmt = agg_stmt.where(SessionRow.namespace == namespace)
            meta_stmt = meta_stmt.where(SessionRow.namespace == namespace)
        elif namespaces is not None:
            agg_stmt = agg_stmt.where(SessionRow.namespace.in_(namespaces))
            meta_stmt = meta_stmt.where(SessionRow.namespace.in_(namespaces))

        async with self.session_factory() as db:
            total, active, completed, errors, avg_dur = (await db.execute(agg_stmt)).one()
            meta_rows = list((await db.execute(meta_stmt)).scalars().all())

        ttfbs: list[float] = []
        ttfas: list[float] = []
        llm_tokens = 0
        tts_chars = 0
        for raw_meta in meta_rows:
            meta = _json_field(raw_meta, {})
            # Runner metrics live under runnerMetrics (H5).
            nested = meta.get("runnerMetrics") if isinstance(meta, dict) else None
            m = nested if isinstance(nested, dict) else {}
            try:
                int(m.get("llmTokens", 0) or 0)
                int(m.get("ttsChars", 0) or 0)
            except (TypeError, ValueError):
                m = {k: v for k, v in m.items() if k not in ("llmTokens", "ttsChars")}
            if isinstance(m.get("ttfbMs"), (int, float)):
                ttfbs.append(float(m["ttfbMs"]))
            if isinstance(m.get("ttfaMs"), (int, float)):
                ttfas.append(float(m["ttfaMs"]))
            llm_tokens += int(m.get("llmTokens", 0) or 0)
            tts_chars += int(m.get("ttsChars", 0) or 0)

        ttfbs_sorted = sorted(ttfbs)
        ttfas_sorted = sorted(ttfas)
        return SessionAnalyticsResponse(
            totalSessions=int(total or 0),
            activeSessions=int(active or 0),
            completedSessions=int(completed or 0),
            errorSessions=int(errors or 0),
            avgDurationMs=round(float(avg_dur), 1) if avg_dur is not None else 0.0,
            avgTtfbMs=round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else None,
            p50TtfbMs=_percentile(ttfbs_sorted, 50.0),
            p95TtfbMs=_percentile(ttfbs_sorted, 95.0),
            avgTtfaMs=round(sum(ttfas) / len(ttfas), 1) if ttfas else None,
            p50TtfaMs=_percentile(ttfas_sorted, 50.0),
            p95TtfaMs=_percentile(ttfas_sorted, 95.0),
            totalLlmTokens=llm_tokens,
            totalTtsChars=tts_chars,
        )

    # ---------- Agent Revision History & Metrics ----------

    def _key_lock(self, key: str) -> asyncio.Lock:
        """Per-process lock for ``key``; cuts IntegrityError retries between local writers.

        Weakly held, so an entry disappears once no coroutine holds or waits on it (C2: the old
        dict was cleared wholesale at 2048 keys, dropping locks that were still held). Across
        replicas, the unique indexes plus the writers' retry loops keep numbering consistent.
        """
        locks: weakref.WeakValueDictionary[str, asyncio.Lock] | None = getattr(
            self, "_write_locks", None
        )
        if locks is None:
            locks = weakref.WeakValueDictionary()
            self._write_locks = locks
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        return lock

    async def record_agent_revision(
        self,
        namespace: str,
        agent_name: str,
        revision: str,
        spec_dict: dict[str, Any],
        bot_code: str | None = None,
        created_by: str | None = None,
        note: str = "",
        is_rollback: bool = False,
    ) -> AgentRevisionRow:
        async with self._key_lock(f"rev:{namespace}/{agent_name}"):
            for attempt in range(_NUMBERING_ATTEMPTS):
                async with self.session_factory() as db:
                    max_num_res = await db.execute(
                        select(func.max(AgentRevisionRow.revision_number)).where(
                            AgentRevisionRow.namespace == namespace,
                            AgentRevisionRow.agent_name == agent_name,
                        )
                    )
                    next_num = int(max_num_res.scalar_one() or 0) + 1
                    clean_spec = dict(spec_dict)
                    clean_spec.pop("canary", None)
                    row = AgentRevisionRow(
                        id=str(uuid.uuid4()),
                        namespace=namespace,
                        agent_name=agent_name,
                        revision=revision,
                        revision_number=next_num,
                        spec_json=json.dumps(clean_spec),
                        bot_code=bot_code,
                        created_by=created_by,
                        note=note or "",
                        is_rollback=is_rollback,
                        created_at=datetime.now(UTC),
                    )
                    db.add(row)
                    try:
                        await db.commit()
                    except IntegrityError:
                        await db.rollback()
                        if attempt == _NUMBERING_ATTEMPTS - 1:
                            raise
                        await _numbering_backoff(attempt)
                        continue
                    await db.refresh(row)
                    return row
            raise RuntimeError("Failed to record agent revision after retries")

    async def list_agent_revisions(
        self, namespace: str, agent_name: str, limit: int = 50
    ) -> list[AgentRevisionRow]:
        stmt = (
            select(AgentRevisionRow)
            .where(
                AgentRevisionRow.namespace == namespace,
                AgentRevisionRow.agent_name == agent_name,
            )
            .order_by(AgentRevisionRow.revision_number.desc())
            .limit(limit)
        )
        async with self.session_factory() as db:
            return list((await db.execute(stmt)).scalars().all())

    async def get_agent_revision(
        self, namespace: str, agent_name: str, revision_or_id: str
    ) -> AgentRevisionRow | None:
        async with self.session_factory() as db:
            by_id = await db.execute(
                select(AgentRevisionRow).where(
                    AgentRevisionRow.namespace == namespace,
                    AgentRevisionRow.agent_name == agent_name,
                    AgentRevisionRow.id == revision_or_id,
                )
            )
            found = by_id.scalar_one_or_none()
            if found is not None:
                return found
            by_rev = await db.execute(
                select(AgentRevisionRow)
                .where(
                    AgentRevisionRow.namespace == namespace,
                    AgentRevisionRow.agent_name == agent_name,
                    AgentRevisionRow.revision == revision_or_id,
                )
                .order_by(AgentRevisionRow.revision_number.desc())
                .limit(1)
            )
            return by_rev.scalar_one_or_none()

    async def delete_agent_revisions(self, namespace: str, agent_name: str) -> None:
        async with self.session_factory() as db:
            await db.execute(
                delete(AgentRevisionRow).where(
                    AgentRevisionRow.namespace == namespace,
                    AgentRevisionRow.agent_name == agent_name,
                )
            )
            await db.commit()

    async def compute_revision_metrics(
        self, namespace: str, agent_name: str, revisions: list[str] | None = None
    ) -> dict[str, RevisionMetricsSummary]:
        if revisions is not None and not revisions:
            return {}

        agg_stmt = (
            select(
                SessionRow.revision,
                func.count(SessionRow.session_id),
                func.coalesce(func.sum(case((SessionRow.status == "active", 1), else_=0)), 0),
                func.coalesce(func.sum(case((SessionRow.status == "completed", 1), else_=0)), 0),
                func.coalesce(func.sum(case((SessionRow.status == "error", 1), else_=0)), 0),
                func.avg(SessionRow.duration_ms),
            )
            .where(
                SessionRow.namespace == namespace,
                SessionRow.agent_name == agent_name,
            )
            .group_by(SessionRow.revision)
        )
        meta_stmt = (
            select(SessionRow.revision, SessionRow.metadata_json)
            .where(
                SessionRow.namespace == namespace,
                SessionRow.agent_name == agent_name,
                SessionRow.metadata_json.is_not(None),
                SessionRow.metadata_json != "{}",
                SessionRow.metadata_json != "",
            )
            .order_by(SessionRow.started_at.desc())
            .limit(5000)
        )
        if revisions:
            agg_stmt = agg_stmt.where(SessionRow.revision.in_(revisions))
            meta_stmt = meta_stmt.where(SessionRow.revision.in_(revisions))

        async with self.session_factory() as db:
            agg_rows = list((await db.execute(agg_stmt)).all())
            meta_rows = list((await db.execute(meta_stmt)).all())

        ttfbs_by_rev: dict[str, list[float]] = {}
        for rev, raw_meta in meta_rows:
            meta = _json_field(raw_meta, {})
            nested = meta.get("runnerMetrics") if isinstance(meta, dict) else None
            m = nested if isinstance(nested, dict) else {}
            if isinstance(m.get("ttfbMs"), (int, float)):
                ttfbs_by_rev.setdefault(rev, []).append(float(m["ttfbMs"]))

        out: dict[str, RevisionMetricsSummary] = {}
        for rev, total_r, active_r, completed_r, errors_r, avg_dur in agg_rows:
            total = int(total_r or 0)
            active = int(active_r or 0)
            completed = int(completed_r or 0)
            errors = int(errors_r or 0)
            ttfbs = ttfbs_by_rev.get(rev, [])
            finished = completed + errors
            err_rate = round((errors / finished) * 100.0, 2) if finished > 0 else 0.0
            out[rev] = RevisionMetricsSummary(
                totalSessions=total,
                activeSessions=active,
                completedSessions=completed,
                errorSessions=errors,
                errorRate=err_rate,
                avgDurationMs=round(float(avg_dur), 1) if avg_dur is not None else 0.0,
                avgTtfbMs=round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else None,
            )
        return out

    # ---------- Organization Usage Quotas ----------

    async def get_org_quota(self, namespace: str) -> OrgQuotaRow | None:
        async with self.session_factory() as db:
            return await db.get(OrgQuotaRow, namespace)

    async def upsert_org_quota(
        self,
        namespace: str,
        *,
        max_concurrent_sessions: int | None,
        max_monthly_minutes: int | None,
        max_monthly_sessions: int | None,
        max_agents: int | None,
    ) -> OrgQuotaRow:
        now = datetime.now(UTC)
        async with self.session_factory() as db:
            row = await db.get(OrgQuotaRow, namespace)
            if row is None:
                row = OrgQuotaRow(
                    namespace=namespace,
                    max_concurrent_sessions=max_concurrent_sessions,
                    max_monthly_minutes=max_monthly_minutes,
                    max_monthly_sessions=max_monthly_sessions,
                    max_agents=max_agents,
                    updated_at=now,
                )
                db.add(row)
            else:
                row.max_concurrent_sessions = max_concurrent_sessions
                row.max_monthly_minutes = max_monthly_minutes
                row.max_monthly_sessions = max_monthly_sessions
                row.max_agents = max_agents
                row.updated_at = now
            await db.commit()
            await db.refresh(row)
            return row

    async def compute_org_usage(
        self, namespace: str, *, agent_count: int = 0
    ) -> OrgUsageSummary:
        now = datetime.now(UTC)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_str = month_start.strftime("%Y-%m")
        async with self.session_factory() as db:
            active_count = int(
                (
                    await db.execute(
                        select(func.count(SessionRow.session_id)).where(
                            SessionRow.namespace == namespace,
                            SessionRow.status == "active",
                        )
                    )
                ).scalar_one()
                or 0
            )
            month_count, settled_ms = (
                await db.execute(
                    select(
                        func.count(SessionRow.session_id),
                        func.coalesce(
                            func.sum(
                                case((SessionRow.duration_ms > 0, SessionRow.duration_ms), else_=0)
                            ),
                            0,
                        ),
                    ).where(
                        SessionRow.namespace == namespace,
                        SessionRow.started_at >= month_start,
                    )
                )
            ).one()
            live_started_rows = list(
                (
                    await db.execute(
                        select(SessionRow.started_at).where(
                            SessionRow.namespace == namespace,
                            SessionRow.status == "active",
                            SessionRow.started_at >= month_start,
                            SessionRow.duration_ms.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )

        total_ms = int(settled_ms or 0)
        # Cap each in-flight session at the 4-hour maxDurationSeconds ceiling so an orphaned
        # row waiting for the reaper can never accrue unbounded phantom monthly minutes.
        max_live_ms = 14400 * 1000
        for started_at in live_started_rows:
            elapsed_ms = max(0, int((now - _as_utc(started_at)).total_seconds() * 1000))
            total_ms += min(elapsed_ms, max_live_ms)

        return OrgUsageSummary(
            month=month_str,
            activeSessions=active_count,
            monthlyMinutes=round(total_ms / 60000.0, 2),
            monthlySessions=int(month_count or 0),
            agentCount=agent_count,
        )

    # ---------- SAML 2.0 & SCIM 2.0 Users + SCIM Tokens ----------

    async def create_scim_user(
        self,
        *,
        email: str,
        name: str,
        role: str = "viewer",
        allowed_namespaces: list[str] | None = None,
        external_id: str | None = None,
        is_active: bool = True,
    ) -> UserResponse:
        now = datetime.now(UTC)
        row = UserRow(
            id=str(uuid.uuid4()),
            email=email.strip().lower(),
            name=name.strip() or email.strip().split("@", 1)[0],
            role=role,
            auth_provider="scim",
            external_id=external_id,
            allowed_namespaces_json=json.dumps(allowed_namespaces or [DEFAULT_AGENTS_NAMESPACE]),
            is_active=is_active,
            created_at=now,
        )
        return (await self._insert(row)).to_response()

    async def update_scim_user(
        self,
        user_id: str,
        *,
        email: str | None = None,
        name: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        external_id: str | None = None,
        allowed_namespaces: list[str] | None = None,
        default_namespace: str = DEFAULT_AGENTS_NAMESPACE,
    ) -> UserResponse | None:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return None
            if (
                role is not None
                and role != row.role
                and role != "system_admin"
                and allowed_namespaces is None
                and "*" in row.parsed_namespaces()
            ):
                # S2: an IdP role change never keeps cluster-wide scope implicitly.
                allowed_namespaces = [default_namespace]
            if email is not None:
                norm = email.strip().lower()
                if norm != row.email:
                    clash = await db.execute(
                        select(UserRow).where((UserRow.email == norm) & (UserRow.id != row.id))
                    )
                    if clash.scalar_one_or_none() is not None:
                        raise ValueError(f"User '{norm}' already exists")
                    row.email = norm
            if name is not None:
                row.name = name
            if role is not None:
                row.role = role
            if is_active is not None:
                row.is_active = is_active
            if external_id is not None:
                row.external_id = external_id
            if allowed_namespaces is not None:
                row.allowed_namespaces_json = json.dumps(allowed_namespaces)
            await _revoke_owner_keys(db, row.id, row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def create_scim_token(
        self,
        name: str,
        created_by: str | None = None,
        expires_in_days: int | None = None,
        allowed_namespaces: list[str] | None = None,
    ) -> ScimTokenCreatedResponse:
        plaintext = f"scim_{secrets.token_urlsafe(32)}"
        prefix = plaintext[:13] + "..."
        now = datetime.now(UTC)
        expires_at = (now + timedelta(days=expires_in_days)) if expires_in_days else None
        row = ScimTokenRow(
            id=str(uuid.uuid4()),
            name=name,
            token_prefix=prefix,
            token_hash=hash_api_key(plaintext),
            created_by=created_by,
            created_at=now,
            expires_at=expires_at,
            allowed_namespaces_json=json.dumps(allowed_namespaces or [DEFAULT_AGENTS_NAMESPACE]),
        )
        await self._insert(row)
        return ScimTokenCreatedResponse(**row.to_response().model_dump(), token=plaintext)

    async def list_scim_tokens(self) -> list[ScimTokenResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(ScimTokenRow).order_by(ScimTokenRow.created_at.desc()))
            return [r.to_response() for r in res.scalars().all()]

    async def revoke_scim_token(self, token_id: str) -> ScimTokenResponse | None:
        async with self.session_factory() as db:
            row = await db.get(ScimTokenRow, token_id)
            if row is None:
                return None
            if row.revoked_at is None:
                row.revoked_at = datetime.now(UTC)
                await db.commit()
                await db.refresh(row)
            return row.to_response()

    async def verify_scim_token(self, plaintext: str) -> ScimTokenResponse | None:
        now = datetime.now(UTC)
        async with self.session_factory() as db:
            row = await _live_credential(db, ScimTokenRow.token_hash, hash_api_key(plaintext), now)
            return None if row is None else await _touch_credential(db, row, now)

    # ---------- Call Session Timeline Events ----------

    async def append_session_events(
        self,
        session_id: str,
        events: list[SessionEventInput],
        *,
        max_events_per_session: int = 2000,
    ) -> int:
        """Persist a bounded batch of runner-emitted call timeline events for ``session_id``."""
        if not events:
            return 0
        async with self._key_lock(f"ev:{session_id}"):
            for attempt in range(_NUMBERING_ATTEMPTS):
                try:
                    return await self._insert_session_events(
                        session_id, events, max_events_per_session
                    )
                except IntegrityError:
                    # Another replica took the same seq numbers: re-read and renumber.
                    if attempt == _NUMBERING_ATTEMPTS - 1:
                        raise
                    await _numbering_backoff(attempt)
        return 0

    async def _insert_session_events(
        self, session_id: str, events: list[SessionEventInput], max_events_per_session: int
    ) -> int:
        async with self.session_factory() as db:
            count_res = await db.execute(
                select(func.count(SessionEventRow.id)).where(
                    SessionEventRow.session_id == session_id
                )
            )
            existing_count = int(count_res.scalar_one() or 0)
            remaining = max(0, max_events_per_session - existing_count)
            if remaining == 0:
                return 0

            max_seq_res = await db.execute(
                select(func.max(SessionEventRow.seq)).where(
                    SessionEventRow.session_id == session_id
                )
            )
            next_seq = int(max_seq_res.scalar_one() or 0) + 1

            # Delivery is at-least-once: a runner that lost the response to a batch the gateway
            # had already stored sends it again. A runner event's (timestamp, type, offset) is
            # unique in practice (microsecond timestamps), so skip the ones already stored. A
            # session holds at most max_events_per_session rows, so reading them is bounded.
            if any(ev.timestamp is not None for ev in events):
                seen_res = await db.execute(
                    select(
                        SessionEventRow.timestamp,
                        SessionEventRow.event_type,
                        SessionEventRow.offset_ms,
                    ).where(SessionEventRow.session_id == session_id)
                )
                seen = {(_as_utc(ts), et, off) for ts, et, off in seen_res.all()}
                events = [
                    ev
                    for ev in events
                    if ev.timestamp is None
                    or (_as_utc(ev.timestamp), ev.eventType, ev.offsetMs) not in seen
                ]

            now = datetime.now(UTC)
            to_insert = events[:remaining]
            for ev in to_insert:
                seq = ev.seq if (ev.seq is not None and ev.seq >= next_seq) else next_seq
                next_seq = seq + 1
                db.add(
                    SessionEventRow(
                        id=str(uuid.uuid4()),
                        session_id=session_id,
                        seq=seq,
                        timestamp=ev.timestamp or now,
                        offset_ms=ev.offsetMs,
                        duration_ms=ev.durationMs,
                        turn_index=ev.turnIndex,
                        category=ev.category,
                        event_type=ev.eventType,
                        actor=ev.actor,
                        title=ev.title,
                        text=ev.text,
                        status=ev.status,
                        payload_json=json.dumps(ev.payload or {}, default=str),
                    )
                )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                raise
            return len(to_insert)

    async def purge_session_events(self, older_than: datetime) -> int:
        """Delete timeline events of sessions that started before ``older_than`` (C1)."""
        old_sessions = select(SessionRow.session_id).where(SessionRow.started_at < older_than)
        async with self.session_factory() as db:
            res = await db.execute(
                delete(SessionEventRow).where(SessionEventRow.session_id.in_(old_sessions))
            )
            await db.commit()
            return int(res.rowcount or 0)

    # ---------- Call Audio Recordings ----------

    async def save_session_recording(
        self,
        *,
        session_id: str,
        namespace: str,
        agent_name: str,
        content_type: str,
        audio_bytes: bytes | None = None,
        size_bytes: int | None = None,
        duration_ms: int | None = None,
        storage_uri: str | None = None,
    ) -> SessionRecordingRow:
        now = datetime.now(UTC)
        size = (
            size_bytes
            if size_bytes is not None
            else (len(audio_bytes) if audio_bytes is not None else 0)
        )
        async with self.session_factory() as db:
            row = await db.get(SessionRecordingRow, session_id)
            if row is None:
                row = SessionRecordingRow(
                    session_id=session_id,
                    namespace=namespace,
                    agent_name=agent_name,
                    content_type=content_type,
                    size_bytes=size,
                    duration_ms=duration_ms,
                    storage_uri=storage_uri,
                    audio_blob=audio_bytes,
                    created_at=now,
                )
                db.add(row)
            else:
                row.content_type = content_type
                row.size_bytes = size
                if duration_ms is not None:
                    row.duration_ms = duration_ms
                if storage_uri is not None:
                    row.storage_uri = storage_uri
                row.audio_blob = audio_bytes
                row.created_at = now
            await db.commit()
            return row

    async def get_session_recording(
        self, session_id: str, *, include_blob: bool = False
    ) -> SessionRecordingRow | None:
        stmt = select(SessionRecordingRow).where(SessionRecordingRow.session_id == session_id)
        if not include_blob:
            stmt = stmt.options(defer(SessionRecordingRow.audio_blob))
        async with self.session_factory() as db:
            res = await db.execute(stmt)
            return res.scalar_one_or_none()

    async def purge_session_recordings_with_uris(
        self, older_than: datetime
    ) -> tuple[int, list[str]]:
        """Delete recording rows older than ``older_than`` and return their external URIs."""
        old_sessions = select(SessionRow.session_id).where(SessionRow.started_at < older_than)
        predicate = SessionRecordingRow.session_id.in_(old_sessions) | (
            SessionRecordingRow.created_at < older_than
        )
        async with self.session_factory() as db:
            uri_res = await db.execute(
                select(SessionRecordingRow.storage_uri).where(
                    predicate, SessionRecordingRow.storage_uri.is_not(None)
                )
            )
            uris = [str(u) for u in uri_res.scalars().all() if u]
            res = await db.execute(delete(SessionRecordingRow).where(predicate))
            await db.commit()
            return int(res.rowcount or 0), uris

    async def purge_session_recordings(self, older_than: datetime) -> int:
        """Delete stored call recordings older than ``older_than``."""
        count, _ = await self.purge_session_recordings_with_uris(older_than)
        return count

    async def list_active_sessions(
        self, *, older_than: datetime | None = None, limit: int = 500
    ) -> list[SessionRecordResponse]:
        """Return currently active sessions (optionally started before ``older_than``)."""
        stmt = select(SessionRow).where(SessionRow.status == "active")
        if older_than is not None:
            stmt = stmt.where(SessionRow.started_at <= older_than)
        stmt = stmt.order_by(SessionRow.started_at.asc()).limit(limit)
        async with self.session_factory() as db:
            res = await db.execute(stmt)
            return [r.to_response() for r in res.scalars().all()]

    async def purge_webhook_deliveries(self, older_than: datetime) -> int:
        """Delete historical webhook delivery records older than ``older_than``."""
        async with self.session_factory() as db:
            res = await db.execute(
                delete(WebhookDeliveryRow).where(
                    WebhookDeliveryRow.created_at < older_than,
                    (WebhookDeliveryRow.success.is_(True))
                    | (WebhookDeliveryRow.next_retry_at.is_(None)),
                )
            )
            await db.commit()
            return int(res.rowcount or 0)

    async def purge_old_sessions(self, older_than: datetime) -> int:
        """Delete finished sessions (and any leftover events) older than ``older_than``."""
        async with self.session_factory() as db:
            old_ids = select(SessionRow.session_id).where(
                SessionRow.status != "active",
                SessionRow.started_at < older_than,
            )
            await db.execute(delete(SessionEventRow).where(SessionEventRow.session_id.in_(old_ids)))
            res = await db.execute(
                delete(SessionRow).where(
                    SessionRow.status != "active",
                    SessionRow.started_at < older_than,
                )
            )
            await db.commit()
            return int(res.rowcount or 0)

    async def purge_audit_logs(self, older_than: datetime) -> int:
        """Delete audit log entries older than ``older_than``."""
        async with self.session_factory() as db:
            res = await db.execute(
                delete(AuditLogRow).where(AuditLogRow.timestamp < older_than)
            )
            await db.commit()
            return int(res.rowcount or 0)

    async def prune_agent_revisions(self, keep_latest: int = 50) -> int:
        """Keep at most ``keep_latest`` revision snapshots per ``(namespace, agent_name)``."""
        if keep_latest <= 0:
            return 0
        deleted = 0
        async with self.session_factory() as db:
            pairs_res = await db.execute(
                select(AgentRevisionRow.namespace, AgentRevisionRow.agent_name)
                .group_by(AgentRevisionRow.namespace, AgentRevisionRow.agent_name)
                .having(func.count(AgentRevisionRow.id) > keep_latest)
            )
            for ns, agent_name in pairs_res.all():
                keep_res = await db.execute(
                    select(AgentRevisionRow.id)
                    .where(
                        AgentRevisionRow.namespace == ns,
                        AgentRevisionRow.agent_name == agent_name,
                    )
                    .order_by(AgentRevisionRow.revision_number.desc())
                    .limit(keep_latest)
                )
                keep_ids = list(keep_res.scalars().all())
                if not keep_ids:
                    continue
                res = await db.execute(
                    delete(AgentRevisionRow).where(
                        AgentRevisionRow.namespace == ns,
                        AgentRevisionRow.agent_name == agent_name,
                        AgentRevisionRow.id.not_in(keep_ids),
                    )
                )
                deleted += int(res.rowcount or 0)
            if deleted:
                await db.commit()
        return deleted

    async def get_session_timeline(self, session_id: str) -> SessionTimelineResponse | None:
        """Return full chronological call events plus computed per-turn & tool summaries."""
        async with self.session_factory() as db:
            sess_row = await db.get(SessionRow, session_id)
            if sess_row is None:
                return None
            ev_res = await db.execute(
                select(SessionEventRow)
                .where(SessionEventRow.session_id == session_id)
                .order_by(SessionEventRow.offset_ms.asc(), SessionEventRow.seq.asc())
            )
            ev_rows = list(ev_res.scalars().all())

        session_resp = sess_row.to_response()
        events = [r.to_response() for r in ev_rows]

        # Build per-turn summaries and session rollups
        turns_map: dict[int, dict[str, Any]] = {}
        llm_ttfbs: list[float] = []
        tts_ttfbs: list[float] = []
        total_llm_tokens = 0
        total_tts_chars = 0
        tool_calls = 0
        tool_errors = 0
        interruptions = 0
        errors = 0

        for ev in events:
            p = ev.payload or {}
            if ev.category == "interruption":
                interruptions += 1
            if ev.category == "error" or ev.status == "error":
                errors += 1
            if ev.category == "tool" and ev.eventType in (
                "tool.completed",
                "tool.error",
                "tool.cancelled",
            ):
                tool_calls += 1
                if ev.status == "error" or ev.eventType == "tool.error":
                    tool_errors += 1
            elif ev.category == "tool" and ev.eventType == "tool.started":
                # Count in-progress tools only if not settled yet later
                pass

            if ev.category == "metric":
                proc = str(p.get("processor") or "").lower()
                ttfb = p.get("ttfbMs")
                if isinstance(ttfb, (int, float)):
                    if "tts" in proc or p.get("stage") == "tts":
                        tts_ttfbs.append(float(ttfb))
                    elif "llm" in proc or p.get("stage") == "llm":
                        llm_ttfbs.append(float(ttfb))
                if isinstance(p.get("llmTokens"), (int, float)):
                    total_llm_tokens += int(p["llmTokens"])
                if isinstance(p.get("promptTokens"), (int, float)) or isinstance(
                    p.get("completionTokens"), (int, float)
                ):
                    total_llm_tokens += int(p.get("promptTokens") or 0) + int(
                        p.get("completionTokens") or 0
                    )
                if isinstance(p.get("ttsChars"), (int, float)):
                    total_tts_chars += int(p["ttsChars"])

            t_idx = ev.turnIndex
            if t_idx is not None and t_idx > 0:
                td = turns_map.setdefault(
                    t_idx,
                    {
                        "turnIndex": t_idx,
                        "startedAtMs": ev.offsetMs,
                        "endedAtMs": ev.offsetMs + (ev.durationMs or 0),
                        "userTexts": [],
                        "botTexts": [],
                        "interrupted": False,
                        "toolCalls": 0,
                        "sttMs": None,
                        "llmTtfbMs": None,
                        "toolMs": 0.0,
                        "hasToolMs": False,
                        "ttsTtfbMs": None,
                    },
                )
                td["startedAtMs"] = min(td["startedAtMs"], ev.offsetMs)
                td["endedAtMs"] = max(td["endedAtMs"], ev.offsetMs + (ev.durationMs or 0))
                if ev.eventType == "user.transcript" and ev.text:
                    td["userTexts"].append(ev.text)
                elif ev.eventType in ("llm.response", "bot.transcript") and ev.text:
                    td["botTexts"].append(ev.text)
                elif ev.category == "interruption":
                    td["interrupted"] = True
                elif ev.category == "tool" and ev.eventType in (
                    "tool.completed",
                    "tool.error",
                    "tool.cancelled",
                ):
                    td["toolCalls"] += 1
                    if ev.durationMs is not None:
                        td["toolMs"] += float(ev.durationMs)
                        td["hasToolMs"] = True
                elif ev.category == "metric":
                    proc = str(p.get("processor") or "").lower()
                    ttfb = p.get("ttfbMs")
                    if isinstance(ttfb, (int, float)):
                        if "stt" in proc or p.get("stage") == "stt":
                            td["sttMs"] = round(float(ttfb), 1)
                        elif "tts" in proc or p.get("stage") == "tts":
                            td["ttsTtfbMs"] = round(float(ttfb), 1)
                        elif "llm" in proc or p.get("stage") == "llm":
                            td["llmTtfbMs"] = round(float(ttfb), 1)

        # If a tool only has tool.started (still running live), count it too
        started_ids = {
            ev.payload.get("toolCallId")
            for ev in events
            if ev.category == "tool"
            and ev.eventType == "tool.started"
            and ev.payload.get("toolCallId")
        }
        settled_ids = {
            ev.payload.get("toolCallId")
            for ev in events
            if ev.category == "tool"
            and ev.eventType in ("tool.completed", "tool.error", "tool.cancelled")
            and ev.payload.get("toolCallId")
        }
        tool_calls += len(started_ids - settled_ids)

        turns: list[SessionTurnSummary] = []
        for idx in sorted(turns_map.keys()):
            td = turns_map[idx]
            dur = max(0, td["endedAtMs"] - td["startedAtMs"])
            tool_ms_val = round(td["toolMs"], 1) if td["hasToolMs"] else None
            parts = [v for v in (td["sttMs"], td["llmTtfbMs"], tool_ms_val, td["ttsTtfbMs"]) if v]
            turns.append(
                SessionTurnSummary(
                    turnIndex=idx,
                    startedAtMs=td["startedAtMs"],
                    endedAtMs=td["endedAtMs"],
                    durationMs=dur,
                    userText=" ".join(td["userTexts"]) if td["userTexts"] else None,
                    botText=" ".join(td["botTexts"]) if td["botTexts"] else None,
                    interrupted=td["interrupted"],
                    toolCalls=td["toolCalls"],
                    sttMs=td["sttMs"],
                    llmTtfbMs=td["llmTtfbMs"],
                    toolMs=tool_ms_val,
                    ttsTtfbMs=td["ttsTtfbMs"],
                    totalLatencyMs=round(sum(parts), 1) if parts else None,
                )
            )

        summary = SessionTimelineSummary(
            totalEvents=len(events),
            turnCount=len(turns),
            toolCallCount=tool_calls,
            toolErrorCount=tool_errors,
            interruptionCount=interruptions,
            errorCount=errors,
            avgLlmTtfbMs=round(sum(llm_ttfbs) / len(llm_ttfbs), 1) if llm_ttfbs else None,
            avgTtsTtfbMs=round(sum(tts_ttfbs) / len(tts_ttfbs), 1) if tts_ttfbs else None,
            totalLlmTokens=total_llm_tokens,
            totalTtsChars=total_tts_chars,
        )
        return SessionTimelineResponse(
            session=session_resp,
            summary=summary,
            turns=turns,
            events=events,
        )


class UserRow(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_provider_subject", "auth_provider", "oauth_subject"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(32), default="operator")
    auth_provider: Mapped[str] = mapped_column(String(32), default="local")
    oauth_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_namespaces_json: Mapped[str] = mapped_column(Text, default="[]")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def parsed_namespaces(self) -> list[str]:
        return _parse_namespaces(self.allowed_namespaces_json)

    def to_response(self) -> UserResponse:
        return UserResponse(
            id=self.id,
            email=self.email,
            name=self.name,
            role=self.role,
            authProvider=self.auth_provider,
            allowedNamespaces=self.parsed_namespaces(),
            isActive=self.is_active,
            externalId=self.external_id,
            createdAt=self.created_at,
            lastLoginAt=self.last_login_at,
        )


class ApiKeyRow(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    key_type: Mapped[str] = mapped_column(String(16), index=True)  # public | private
    key_prefix: Mapped[str] = mapped_column(String(32))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(32), default="operator")
    allowed_namespaces_json: Mapped[str] = mapped_column(Text, default="[]")
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    owner_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def parsed_namespaces(self) -> list[str]:
        return _parse_namespaces(self.allowed_namespaces_json)

    def to_response(self) -> ApiKeyResponse:
        return ApiKeyResponse(
            id=self.id,
            name=self.name,
            keyType=self.key_type,
            keyPrefix=self.key_prefix,
            role=self.role,
            allowedNamespaces=self.parsed_namespaces(),
            createdBy=self.created_by,
            ownerUserId=self.owner_user_id,
            createdAt=self.created_at,
            lastUsedAt=self.last_used_at,
            expiresAt=self.expires_at,
            revokedAt=self.revoked_at,
            isRevoked=self.revoked_at is not None,
        )


class AuditLogRow(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, default=lambda: datetime.now(UTC)
    )
    actor_email: Mapped[str] = mapped_column(String(255), index=True)
    actor_role: Mapped[str] = mapped_column(String(32))
    auth_type: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(64), index=True)
    resource_type: Mapped[str] = mapped_column(String(64), index=True)
    resource_id: Mapped[str | None] = mapped_column(String(256), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), default="success")
    details_json: Mapped[str] = mapped_column(Text, default="{}")

    def to_response(self) -> AuditLogResponse:
        details = _json_field(self.details_json, {})
        return AuditLogResponse(
            id=self.id,
            timestamp=self.timestamp,
            actorEmail=self.actor_email,
            actorRole=self.actor_role,
            authType=self.auth_type,
            action=self.action,
            resourceType=self.resource_type,
            resourceId=self.resource_id,
            ipAddress=self.ip_address,
            outcome=self.outcome,
            details=details,
        )


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    namespace: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    def to_response(self) -> ProjectResponse:
        return ProjectResponse(
            id=self.id,
            name=self.name,
            namespace=self.namespace,
            description=self.description,
            createdAt=self.created_at,
        )


class WebhookRow(Base):
    __tablename__ = "webhooks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    url: Mapped[str] = mapped_column(Text)
    secret: Mapped[str] = mapped_column(String(128))
    events_json: Mapped[str] = mapped_column(Text, default="[]")
    namespace: Mapped[str] = mapped_column(String(64), default="*")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    def to_response(self) -> WebhookResponse:
        return WebhookResponse(
            id=self.id,
            name=self.name,
            url=self.url,
            events=json.loads(self.events_json or "[]"),
            namespace=self.namespace,
            isActive=self.is_active,
            hasSecret=bool(self.secret),
            createdAt=self.created_at,
        )


class WebhookDeliveryRow(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("ix_webhook_deliveries_pending", "success", "next_retry_at"),
        Index("ix_webhook_deliveries_created_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    webhook_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    def to_response(self) -> WebhookDeliveryResponse:
        return WebhookDeliveryResponse(
            id=self.id,
            webhookId=self.webhook_id,
            eventType=self.event_type,
            statusCode=self.status_code,
            success=self.success,
            error=self.error,
            attempts=self.attempts if self.attempts is not None else 0,
            createdAt=self.created_at,
        )


class SessionRecordingRow(Base):
    __tablename__ = "session_recordings"
    __table_args__ = (Index("ix_session_recordings_created_at", "created_at"),)

    session_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128), index=True)
    agent_name: Mapped[str] = mapped_column(String(128))
    content_type: Mapped[str] = mapped_column(String(64), default="audio/wav")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    storage_uri: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    audio_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class AgentRevisionRow(Base):
    __tablename__ = "agent_revisions"
    __table_args__ = (
        # Unique (C2): concurrent replicas then collide on commit and retry, never duplicate.
        Index(
            "uq_agent_revisions_ns_agent_num",
            "namespace",
            "agent_name",
            "revision_number",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(128), index=True)
    agent_name: Mapped[str] = mapped_column(String(128), index=True)
    revision: Mapped[str] = mapped_column(String(32), index=True)
    revision_number: Mapped[int] = mapped_column(Integer)
    spec_json: Mapped[str] = mapped_column(Text, default="{}")
    bot_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    is_rollback: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )

    def parsed_spec(self) -> dict[str, Any]:
        return _json_field(self.spec_json, {}, dict)

    def to_response(
        self,
        *,
        is_current: bool = False,
        is_canary: bool = False,
        metrics: RevisionMetricsSummary | None = None,
    ) -> AgentRevisionResponse:
        spec = self.parsed_spec()
        return AgentRevisionResponse(
            id=self.id,
            namespace=self.namespace,
            agentName=self.agent_name,
            revision=self.revision,
            revisionNumber=self.revision_number,
            image=str(spec.get("image") or ""),
            agentProfile=str(spec.get("agentProfile") or "agent-1x"),
            codeSha256=spec.get("codeSha256"),
            hasBotCode=self.bot_code is not None,
            createdBy=self.created_by,
            note=self.note or "",
            isRollback=self.is_rollback,
            isCurrent=is_current,
            isCanary=is_canary,
            createdAt=self.created_at,
            spec=spec,
            metrics=metrics or RevisionMetricsSummary(),
        )


class OrgQuotaRow(Base):
    __tablename__ = "org_quotas"

    namespace: Mapped[str] = mapped_column(String(128), primary_key=True)
    max_concurrent_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_monthly_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_monthly_sessions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_agents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class ScimTokenRow(Base):
    __tablename__ = "scim_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    token_prefix: Mapped[str] = mapped_column(String(32))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # NULL only on tokens created before per-tenant scoping (migration 0009): cluster-wide.
    allowed_namespaces_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    def parsed_namespaces(self) -> list[str]:
        if self.allowed_namespaces_json is None:
            return ["*"]
        try:
            parsed = json.loads(self.allowed_namespaces_json)
        except (TypeError, ValueError):
            return []
        return [str(ns) for ns in parsed] if isinstance(parsed, list) else []

    def to_response(self) -> ScimTokenResponse:
        return ScimTokenResponse(
            id=self.id,
            name=self.name,
            tokenPrefix=self.token_prefix,
            createdBy=self.created_by,
            createdAt=self.created_at,
            lastUsedAt=self.last_used_at,
            expiresAt=self.expires_at,
            revokedAt=self.revoked_at,
            isRevoked=self.revoked_at is not None,
            allowedNamespaces=self.parsed_namespaces(),
        )


class SessionEventRow(Base):
    __tablename__ = "session_events"
    __table_args__ = (
        Index("uq_session_events_session_seq", "session_id", "seq", unique=True),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    offset_ms: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    turn_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str] = mapped_column(String(32), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(16), default="system")
    title: Mapped[str] = mapped_column(String(256))
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    payload_json: Mapped[str] = mapped_column(Text, default="{}")

    def to_response(self) -> SessionEventResponse:
        payload = _json_field(self.payload_json, {}, dict)
        return SessionEventResponse(
            id=self.id,
            sessionId=self.session_id,
            seq=self.seq,
            timestamp=self.timestamp,
            offsetMs=self.offset_ms,
            durationMs=self.duration_ms,
            turnIndex=self.turn_index,
            category=self.category,
            eventType=self.event_type,
            actor=self.actor,
            title=self.title,
            text=self.text,
            status=self.status,
            payload=payload,
        )
