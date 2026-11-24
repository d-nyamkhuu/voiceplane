"""Async SQLAlchemy session ledger (metadata only, zero raw audio/PII)."""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pipecat_k8s_common.auth import generate_api_key, hash_api_key, hash_password
from pipecat_k8s_common.models import (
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
    SessionRecordResponse,
    UserResponse,
    WebhookCreatedResponse,
    WebhookDeliveryResponse,
    WebhookResponse,
)
from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func, select, text, update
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
        self.database_url = database_url
        self.engine: AsyncEngine = create_async_engine(database_url, future=True)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def init_db(self) -> None:
        """Initialize or migrate schema (Alembic for persistent DBs, create_all for :memory:)."""
        if ":memory:" in self.database_url:
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            return

        from pipecat_k8s_gateway.migrations_runner import run_alembic_migrations

        await run_alembic_migrations(self.engine)

    async def ping(self) -> bool:
        """Verify database connectivity for Kubernetes readiness probes."""
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True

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
        runner_metrics: dict[str, Any] | None = None,
    ) -> SessionRecordResponse | None:
        """Atomically move an *active* session to a final status.

        Returns the updated record, or ``None`` when the session does not exist or was
        already finished (so duplicate or stale completions are no-ops). Runner-supplied
        metrics are stored under their own ``runnerMetrics`` key and can never overwrite
        gateway-owned metadata such as ``roomName`` or ``egressIds``.
        """
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            if row is None or row.status != "active":
                return None
            now = datetime.now(UTC)
            started = row.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            metadata = json.loads(row.metadata_json or "{}")
            if runner_metrics:
                metadata["runnerMetrics"] = runner_metrics
            result = await db.execute(
                update(SessionRow)
                .where(SessionRow.session_id == session_id, SessionRow.status == "active")
                .values(
                    status=status,
                    exit_reason=exit_reason,
                    ended_at=now,
                    duration_ms=max(0, int((now - started).total_seconds() * 1000)),
                    metadata_json=json.dumps(metadata),
                )
                .execution_options(synchronize_session=False)
            )
            if (result.rowcount or 0) != 1:
                await db.rollback()
                return None
            await db.commit()
        return await self.get_session(session_id)

    async def get_session(self, session_id: str) -> SessionRecordResponse | None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            return row.to_response() if row else None

    async def update_session_metadata(
        self, session_id: str, extra_metadata: dict[str, Any]
    ) -> None:
        async with self.session_factory() as db:
            row = await db.get(SessionRow, session_id)
            if row is None:
                return
            existing = json.loads(row.metadata_json or "{}")
            existing.update(extra_metadata)
            row.metadata_json = json.dumps(existing)
            await db.commit()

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
            row = UserRow(
                id=str(uuid.uuid4()),
                email=email.strip().lower(),
                name=name,
                role="system_admin",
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
        allowed_namespaces: list[str] | None = None,
    ) -> UserResponse:
        row = UserRow(
            id=str(uuid.uuid4()),
            email=email.strip().lower(),
            name=name.strip() or email.split("@", 1)[0],
            role=role,
            auth_provider=auth_provider,
            oauth_subject=oauth_subject,
            password_hash=hash_password(password) if password else None,
            allowed_namespaces_json=json.dumps(allowed_namespaces or ["*"]),
            is_active=True,
            created_at=datetime.now(UTC),
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def upsert_oauth_user(
        self,
        email: str,
        name: str,
        subject: str,
        default_role: str = "viewer",
        synced_role: str | None = None,
        allowed_namespaces: list[str] | None = None,
        default_namespace: str = "pipecat-agents",
        sync_role: bool = False,
        sync_namespaces: bool = False,
        admin_emails: list[str] | None = None,
    ) -> UserResponse:
        norm_email = email.strip().lower()
        if not subject:
            raise ValueError("OAuth2 identity has no subject")
        async with self.session_factory() as db:
            # 1. Returning OAuth2 users are matched ONLY by their immutable subject (L5).
            res = await db.execute(
                select(UserRow).where(
                    (UserRow.auth_provider == "oauth2") & (UserRow.oauth_subject == subject)
                )
            )
            row = res.scalar_one_or_none()
            if row is None:
                # 2. An email already used by any other account (local, or an OAuth2 account
                #    with a different subject) is never linked or taken over.
                em_res = await db.execute(select(UserRow).where(UserRow.email == norm_email))
                if em_res.scalar_one_or_none() is not None:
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
                    auth_provider="oauth2",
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
        allowed_namespaces: list[str] | None = None,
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
            allowed_namespaces_json=json.dumps(allowed_namespaces or ["*"]),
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
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def list_projects(self) -> list[ProjectResponse]:
        async with self.session_factory() as db:
            res = await db.execute(select(ProjectRow).order_by(ProjectRow.created_at.asc()))
            return [r.to_response() for r in res.scalars().all()]

    async def get_project_by_org(self, org: str) -> ProjectResponse | None:
        """Resolve an organization slug/name OR Kubernetes namespace to a Project record."""
        async with self.session_factory() as db:
            res = await db.execute(
                select(ProjectRow).where((ProjectRow.name == org) | (ProjectRow.namespace == org))
            )
            row = res.scalar_one_or_none()
            return row.to_response() if row else None

    async def delete_project(self, project_id: str) -> bool:
        """Delete a project and revoke every grant tied to its namespace (M12).

        Users and API keys lose that namespace from their scope (a key left with no scope is
        revoked), and webhooks bound to it are deleted, so access cannot survive deletion or
        carry over to a future project that reuses the namespace name.
        """
        async with self.session_factory() as db:
            row = await db.get(ProjectRow, project_id)
            if row is None:
                return False
            namespace = row.namespace
            now = datetime.now(UTC)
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
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            base = row.to_response()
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
    ) -> WebhookDeliveryResponse:
        row = WebhookDeliveryRow(
            id=str(uuid.uuid4()),
            webhook_id=webhook_id,
            event_type=event_type,
            status_code=status_code,
            success=success,
            error=error,
            created_at=datetime.now(UTC),
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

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
        stmt = select(SessionRow)
        if namespace and namespace != "*":
            stmt = stmt.where(SessionRow.namespace == namespace)
        elif namespaces is not None:
            stmt = stmt.where(SessionRow.namespace.in_(namespaces))
        async with self.session_factory() as db:
            rows = list((await db.execute(stmt)).scalars().all())

        durations = [r.duration_ms for r in rows if r.duration_ms is not None]
        ttfbs: list[float] = []
        ttfas: list[float] = []
        llm_tokens = 0
        tts_chars = 0
        for r in rows:
            try:
                meta = json.loads(r.metadata_json or "{}")
            except Exception:
                meta = {}
            # Runner metrics live under runnerMetrics (H5); older rows had them top-level.
            nested = meta.get("runnerMetrics") if isinstance(meta, dict) else None
            m = nested if isinstance(nested, dict) else meta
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

        return SessionAnalyticsResponse(
            totalSessions=len(rows),
            activeSessions=sum(1 for r in rows if r.status == "active"),
            completedSessions=sum(1 for r in rows if r.status == "completed"),
            errorSessions=sum(1 for r in rows if r.status == "error"),
            avgDurationMs=round(sum(durations) / len(durations), 1) if durations else 0.0,
            avgTtfbMs=round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else None,
            avgTtfaMs=round(sum(ttfas) / len(ttfas), 1) if ttfas else None,
            totalLlmTokens=llm_tokens,
            totalTtsChars=tts_chars,
        )

    # ---------- Agent Revision History & Metrics ----------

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
            await db.commit()
            await db.refresh(row)
            return row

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
            rows = (
                await db.execute(
                    select(AgentRevisionRow).where(
                        AgentRevisionRow.namespace == namespace,
                        AgentRevisionRow.agent_name == agent_name,
                    )
                )
            ).scalars().all()
            for r in rows:
                await db.delete(r)
            await db.commit()

    async def compute_revision_metrics(
        self, namespace: str, agent_name: str, revisions: list[str] | None = None
    ) -> dict[str, RevisionMetricsSummary]:
        stmt = select(SessionRow).where(
            SessionRow.namespace == namespace,
            SessionRow.agent_name == agent_name,
        )
        if revisions:
            stmt = stmt.where(SessionRow.revision.in_(revisions))
        async with self.session_factory() as db:
            rows = list((await db.execute(stmt)).scalars().all())

        grouped: dict[str, list[SessionRow]] = {}
        for r in rows:
            grouped.setdefault(r.revision, []).append(r)

        out: dict[str, RevisionMetricsSummary] = {}
        for rev, rev_rows in grouped.items():
            total = len(rev_rows)
            active = sum(1 for r in rev_rows if r.status == "active")
            completed = sum(1 for r in rev_rows if r.status == "completed")
            errors = sum(1 for r in rev_rows if r.status == "error")
            durations = [r.duration_ms for r in rev_rows if r.duration_ms is not None]
            ttfbs: list[float] = []
            for r in rev_rows:
                try:
                    meta = json.loads(r.metadata_json or "{}")
                except Exception:
                    meta = {}
                nested = meta.get("runnerMetrics") if isinstance(meta, dict) else None
                m = nested if isinstance(nested, dict) else meta
                if isinstance(m.get("ttfbMs"), (int, float)):
                    ttfbs.append(float(m["ttfbMs"]))
            finished = completed + errors
            err_rate = round((errors / finished) * 100.0, 2) if finished > 0 else 0.0
            out[rev] = RevisionMetricsSummary(
                totalSessions=total,
                activeSessions=active,
                completedSessions=completed,
                errorSessions=errors,
                errorRate=err_rate,
                avgDurationMs=round(sum(durations) / len(durations), 1) if durations else 0.0,
                avgTtfbMs=round(sum(ttfbs) / len(ttfbs), 1) if ttfbs else None,
            )
        return out

    # ---------- Organization Usage Quotas ----------

    async def get_org_quota(self, namespace: str) -> OrgQuotaRow | None:
        async with self.session_factory() as db:
            return await db.get(OrgQuotaRow, namespace)

    async def list_org_quotas(self) -> list[OrgQuotaRow]:
        async with self.session_factory() as db:
            res = await db.execute(select(OrgQuotaRow).order_by(OrgQuotaRow.namespace.asc()))
            return list(res.scalars().all())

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
            active_res = await db.execute(
                select(SessionRow).where(
                    SessionRow.namespace == namespace,
                    SessionRow.status == "active",
                )
            )
            active_rows = list(active_res.scalars().all())
            month_res = await db.execute(
                select(SessionRow).where(
                    SessionRow.namespace == namespace,
                    SessionRow.started_at >= month_start,
                )
            )
            month_rows = list(month_res.scalars().all())

        total_ms = 0
        for r in month_rows:
            if r.duration_ms is not None:
                total_ms += max(0, r.duration_ms)
            elif r.status == "active":
                started = r.started_at
                if started.tzinfo is None:
                    started = started.replace(tzinfo=UTC)
                total_ms += max(0, int((now - started).total_seconds() * 1000))

        return OrgUsageSummary(
            month=month_str,
            activeSessions=len(active_rows),
            monthlyMinutes=round(total_ms / 60000.0, 2),
            monthlySessions=len(month_rows),
            agentCount=agent_count,
        )

    # ---------- SAML 2.0 & SCIM 2.0 Users + SCIM Tokens ----------

    async def upsert_saml_user(
        self,
        email: str,
        name: str,
        subject: str,
        default_role: str = "viewer",
        synced_role: str | None = None,
        allowed_namespaces: list[str] | None = None,
        default_namespace: str = "pipecat-agents",
        sync_role: bool = False,
        sync_namespaces: bool = False,
        admin_emails: list[str] | None = None,
    ) -> UserResponse:
        """Upsert a SAML 2.0 user keyed by immutable NameID (or linking an unbound SCIM user)."""
        norm_email = email.strip().lower()
        async with self.session_factory() as db:
            res = await db.execute(
                select(UserRow).where(
                    UserRow.auth_provider.in_(("saml", "scim")),
                    UserRow.oauth_subject == subject,
                )
            )
            row = res.scalar_one_or_none()
            if row is None:
                em_res = await db.execute(select(UserRow).where(UserRow.email == norm_email))
                existing = em_res.scalar_one_or_none()
                if existing is not None:
                    # Allow binding a pre-provisioned SCIM user on first SAML login;
                    # never hijack a local or oauth2 account.
                    if existing.auth_provider == "scim" and not existing.oauth_subject:
                        row = existing
                        row.oauth_subject = subject
                    else:
                        raise ValueError(
                            "An account already exists with this email; it cannot be linked to a "
                            "different identity automatically"
                        )

            now = datetime.now(UTC)
            if row is None:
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
                    auth_provider="saml",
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
                row.last_login_at = now
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def list_user_rows(self) -> list[UserRow]:
        async with self.session_factory() as db:
            res = await db.execute(select(UserRow).order_by(UserRow.created_at.asc()))
            return list(res.scalars().all())

    async def get_user_by_external_id(self, external_id: str) -> UserRow | None:
        async with self.session_factory() as db:
            res = await db.execute(select(UserRow).where(UserRow.external_id == external_id))
            return res.scalar_one_or_none()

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
            allowed_namespaces_json=json.dumps(allowed_namespaces or ["pipecat-agents"]),
            is_active=is_active,
            created_at=now,
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return row.to_response()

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
    ) -> UserResponse | None:
        async with self.session_factory() as db:
            row = await db.get(UserRow, user_id)
            if row is None:
                return None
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
            await db.commit()
            await db.refresh(row)
            return row.to_response()

    async def create_scim_token(
        self,
        name: str,
        created_by: str | None = None,
        expires_in_days: int | None = None,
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
        )
        async with self.session_factory() as db:
            db.add(row)
            await db.commit()
            await db.refresh(row)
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
        token_hash = hash_api_key(plaintext)
        async with self.session_factory() as db:
            res = await db.execute(
                select(ScimTokenRow).where(ScimTokenRow.token_hash == token_hash)
            )
            row = res.scalar_one_or_none()
            if row is None or row.revoked_at is not None:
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


class UserRow(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(32), default="operator")
    auth_provider: Mapped[str] = mapped_column(String(32), default="local")
    oauth_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_namespaces_json: Mapped[str] = mapped_column(Text, default='["*"]')
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def parsed_namespaces(self) -> list[str]:
        try:
            vals = json.loads(self.allowed_namespaces_json or '["*"]')
            return [str(v) for v in vals] if isinstance(vals, list) else ["*"]
        except Exception:
            return ["*"]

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
    allowed_namespaces_json: Mapped[str] = mapped_column(Text, default='["*"]')
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def parsed_namespaces(self) -> list[str]:
        try:
            vals = json.loads(self.allowed_namespaces_json or '["*"]')
            return [str(v) for v in vals] if isinstance(vals, list) else ["*"]
        except Exception:
            return ["*"]

    def to_response(self) -> ApiKeyResponse:
        return ApiKeyResponse(
            id=self.id,
            name=self.name,
            keyType=self.key_type,
            keyPrefix=self.key_prefix,
            role=self.role,
            allowedNamespaces=self.parsed_namespaces(),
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

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    webhook_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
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
            createdAt=self.created_at,
        )


class AgentRevisionRow(Base):
    __tablename__ = "agent_revisions"
    __table_args__ = (
        Index("ix_agent_revisions_ns_agent_num", "namespace", "agent_name", "revision_number"),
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
        try:
            data = json.loads(self.spec_json or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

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
        )
