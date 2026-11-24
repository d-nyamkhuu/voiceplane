"""Async SQLAlchemy session ledger (metadata only, zero raw audio/PII)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pipecat_k8s_common.auth import generate_api_key, hash_api_key, hash_password
from pipecat_k8s_common.models import (
    ApiKeyCreatedResponse,
    ApiKeyResponse,
    AuditLogResponse,
    SessionRecordResponse,
    UserResponse,
)
from sqlalchemy import Boolean, DateTime, Integer, String, Text, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SessionRow(Base):
    __tablename__ = "sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_name: Mapped[str] = mapped_column(String(128), index=True)
    namespace: Mapped[str] = mapped_column(String(128), default="pipecat-agents")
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
        try:
            meta = json.loads(self.metadata_json or "{}")
        except Exception:
            meta = {}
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


class SessionStore:
    """Async repository for session lifecycle metadata."""

    def __init__(self, database_url: str) -> None:
        self.engine: AsyncEngine = create_async_engine(database_url, future=True)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def init_db(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        await self.engine.dispose()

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
        row = SessionRow(
            session_id=session_id,
            agent_name=agent_name,
            namespace=namespace,
            pod_name=pod_name,
            revision=revision,
            transport=transport,
            status="active",
            started_at=datetime.now(UTC),
            metadata_json=json.dumps(metadata or {}),
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def complete_session(
        self,
        session_id: str,
        status: str = "completed",
        exit_reason: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> SessionRecordResponse | None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            if row is None:
                return None
            now = datetime.now(UTC)
            started = row.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            row.status = status
            row.exit_reason = exit_reason
            row.ended_at = now
            row.duration_ms = max(0, int((now - started).total_seconds() * 1000))
            if extra_metadata:
                existing = json.loads(row.metadata_json or "{}")
                existing.update(extra_metadata)
                row.metadata_json = json.dumps(existing)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def get_session(self, session_id: str) -> SessionRecordResponse | None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            return row.to_response() if row else None

    async def list_sessions(
        self,
        agent_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[SessionRecordResponse]:
        stmt = select(SessionRow).order_by(SessionRow.started_at.desc()).limit(limit)
        if agent_name:
            stmt = stmt.where(SessionRow.agent_name == agent_name)
        if status:
            stmt = stmt.where(SessionRow.status == status)
        async with self.session_factory() as db:
            result = await db.execute(stmt)
            return [r.to_response() for r in result.scalars().all()]

    async def count_sessions(self) -> tuple[int, int]:
        """Return (active_sessions, total_sessions)."""
        async with self.session_factory() as db:
            total = (await db.execute(select(func.count(SessionRow.session_id)))).scalar_one()
            active = (
                await db.execute(
                    select(func.count(SessionRow.session_id)).where(SessionRow.status == "active")
                )
            ).scalar_one()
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
            row = UserRow(
                id=str(uuid.uuid4()),
                email=email.strip().lower(),
                name=name,
                role="admin",
                auth_provider="local",
                password_hash=hash_password(password),
                is_active=True,
                created_at=datetime.now(UTC),
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def list_users(self) -> list[UserResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(UserRow).order_by(UserRow.created_at.asc()))
            return [r.to_response() for r in res.scalars().all()]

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
    ) -> UserResponse:
        row = UserRow(
            id=str(uuid.uuid4()),
            email=email.strip().lower(),
            name=name.strip() or email.split("@", 1)[0],
            role=role,
            auth_provider=auth_provider,
            oauth_subject=oauth_subject,
            password_hash=hash_password(password) if password else None,
            is_active=True,
            created_at=datetime.now(UTC),
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def upsert_oauth_user(
        self, email: str, name: str, subject: str, default_role: str = "operator"
    ) -> UserResponse:
        norm_email = email.strip().lower()
        async with self.session_factory() as db:
            res = await db.execute(select(UserRow).where(UserRow.email == norm_email))
            row = res.scalar_one_or_none()
            now = datetime.now(UTC)
            if row is None:
                user_count = (await db.execute(select(func.count(UserRow.id)))).scalar_one()
                role = "admin" if user_count == 0 else default_role
                row = UserRow(
                    id=str(uuid.uuid4()),
                    email=norm_email,
                    name=name.strip() or norm_email.split("@", 1)[0],
                    role=role,
                    auth_provider="oauth2",
                    oauth_subject=subject,
                    is_active=True,
                    created_at=now,
                    last_login_at=now,
                )
                db.add(row)
            else:
                row.oauth_subject = subject
                if name.strip():
                    row.name = name.strip()
                row.last_login_at = now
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
    ) -> UserResponse | None:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return None
            if name is not None:
                row.name = name
            if role is not None:
                row.role = role
            if is_active is not None:
                row.is_active = is_active
            if password is not None:
                row.password_hash = hash_password(password)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def delete_user(self, user_id: str) -> bool:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return False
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
    ) -> ApiKeyCreatedResponse:
        plaintext, prefix, key_hash = generate_api_key(key_type)
        now = datetime.now(UTC)
        expires_at = now + timedelta(days=expires_in_days) if expires_in_days else None
        row = ApiKeyRow(
            id=str(uuid.uuid4()),
            name=name.strip(),
            key_type=key_type,
            key_prefix=prefix,
            key_hash=key_hash,
            role=role,
            created_by=created_by,
            created_at=now,
            expires_at=expires_at,
        )
        async with self.session_factory() as db:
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
        digest = hash_api_key(plaintext_key)
        async with self.session_factory() as db:
            res = await db.execute(select(ApiKeyRow).where(ApiKeyRow.key_hash == digest))
            row = res.scalar_one_or_none()
            if row is None or row.revoked_at is not None:
                return None
            if row.key_type not in allowed_types:
                return None
            now = datetime.now(UTC)
            if row.expires_at is not None:
                exp = row.expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=UTC)
                if exp < now:
                    return None
            row.last_used_at = now
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def has_active_keys(self, key_type: str | None = None) -> bool:
        stmt = select(func.count(ApiKeyRow.id)).where(ApiKeyRow.revoked_at.is_(None))
        if key_type:
            stmt = stmt.where(ApiKeyRow.key_type == key_type)
        async with self.session_factory() as db:
            return int((await db.execute(stmt)).scalar_one()) > 0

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
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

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


class UserRow(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(32), default="operator")
    auth_provider: Mapped[str] = mapped_column(String(32), default="local")
    oauth_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def to_response(self) -> UserResponse:
        return UserResponse(
            id=self.id,
            email=self.email,
            name=self.name,
            role=self.role,
            authProvider=self.auth_provider,
            isActive=self.is_active,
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
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def to_response(self) -> ApiKeyResponse:
        return ApiKeyResponse(
            id=self.id,
            name=self.name,
            keyType=self.key_type,
            keyPrefix=self.key_prefix,
            role=self.role,
            createdBy=self.created_by,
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
        try:
            details = json.loads(self.details_json or "{}")
        except Exception:
            details = {}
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
