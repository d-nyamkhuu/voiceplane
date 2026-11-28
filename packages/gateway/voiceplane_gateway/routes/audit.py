"""Immutable audit logging routes: filterable query + CSV/JSON compliance export."""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from voiceplane_common.models import AuditLogResponse

from voiceplane_gateway.auth_service import Principal, enforce_namespace_access
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import decode_cursor, encode_cursor
from voiceplane_gateway.deps import Ctx, require_role
from voiceplane_gateway.rate_limit import client_ip

siem_logger = logging.getLogger("voiceplane_gateway.audit")

router = APIRouter(prefix="/v1", tags=["audit"])

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
NEXT_CURSOR_HEADER = "X-Next-Cursor"
_EXPORT_PAGE_ROWS = 1000
_CSV_COLUMNS = (
    "id",
    "timestamp",
    "actorEmail",
    "actorRole",
    "authType",
    "action",
    "resourceType",
    "resourceId",
    "ipAddress",
    "outcome",
    "details",
)


def _csv_safe(value: str) -> str:
    """Neutralise spreadsheet formulas in exported cells (M10, OWASP CSV injection)."""
    text = str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_PREFIXES) else text


def _audit_namespace(namespace: str | None, details: dict[str, Any] | None) -> str | None:
    """The tenant an audit entry concerns: explicit, else ``details["namespace"]``."""
    candidate = namespace
    if candidate is None and details:
        raw = details.get("namespace")
        candidate = raw if isinstance(raw, str) else None
    if not candidate or candidate == "*":
        return None
    return candidate[:128]


async def record_audit(
    ctx: GatewayContext,
    request: Request,
    principal: Principal | None,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
    namespace: str | None = None,
) -> AuditLogResponse:
    """Persist an append-only audit record and emit structured JSON to SIEM stdout.

    ``namespace`` (or, when omitted, ``details["namespace"]``) tags the entry with the tenant
    it concerns so that tenant's admins can read it (DB-5); entries without one are
    cluster-level and visible to system admins only.
    """
    actor_email = principal.email if principal else "anonymous"
    actor_role = principal.role if principal else "none"
    auth_type = principal.auth_type if principal else "none"
    ip = client_ip(request)
    tenant = _audit_namespace(namespace, details)

    entry = await ctx.sessions.append_audit_log(
        actor_email=actor_email,
        actor_role=actor_role,
        auth_type=auth_type,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=ip,
        outcome=outcome,
        details=details or {},
        namespace=tenant,
    )
    siem_logger.info(
        json.dumps(
            {
                "audit": True,
                "id": entry.id,
                "timestamp": entry.timestamp.isoformat(),
                "actor": entry.actorEmail,
                "role": entry.actorRole,
                "authType": entry.authType,
                "action": entry.action,
                "resourceType": entry.resourceType,
                "resourceId": entry.resourceId,
                "namespace": tenant,
                "ip": entry.ipAddress,
                "outcome": entry.outcome,
                "details": entry.details,
            }
        )
    )
    return entry


def _audit_scope(principal: Principal, namespace: str | None) -> list[str] | None:
    """Rows the principal may read: everything for a system admin (optionally one tenant);
    for an org admin only the entries of a tenant they administer, named explicitly."""
    if principal.is_system_admin:
        return [namespace] if namespace and namespace != "*" else None
    if not namespace or namespace == "*":
        raise HTTPException(
            status_code=403,
            detail="Organization admins must pass ?namespace= for one of their organizations",
        )
    enforce_namespace_access(principal, namespace)
    return [namespace]


def _parse_before(cursor: str | None) -> Any:
    if not cursor:
        return None
    try:
        return decode_cursor(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/audit-logs", response_model=list[AuditLogResponse])
async def list_audit_logs(
    ctx: Ctx,
    response: Response,
    action: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    resource_type: str | None = Query(default=None),
    namespace: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
    cursor: str | None = Query(default=None),
    principal: Principal = Depends(require_role("admin")),
) -> list[AuditLogResponse]:
    """Newest first. Keyset-paged: the next page's cursor is in ``X-Next-Cursor``."""
    scope = _audit_scope(principal, namespace)
    rows = await ctx.sessions.list_audit_logs(
        action=action,
        actor_email=actor,
        resource_type=resource_type,
        limit=limit,
        namespaces=scope,
        before=_parse_before(cursor),
    )
    if len(rows) >= limit:
        response.headers[NEXT_CURSOR_HEADER] = encode_cursor(rows[-1].timestamp, rows[-1].id)
    return rows


def _csv_line(values: tuple[str, ...] | list[str]) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerow(values)
    return buf.getvalue()


def _csv_row(r: AuditLogResponse) -> list[str]:
    return [
        _csv_safe(v)
        for v in (
            r.id,
            r.timestamp.isoformat(),
            r.actorEmail,
            r.actorRole,
            r.authType,
            r.action,
            r.resourceType,
            r.resourceId or "",
            r.ipAddress or "",
            r.outcome,
            json.dumps(r.details),
        )
    ]


@router.get("/audit-logs/export")
async def export_audit_logs(
    ctx: Ctx,
    format: str = Query(default="csv", pattern=r"^(csv|json)$"),
    action: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    resource_type: str | None = Query(default=None),
    namespace: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1),
    principal: Principal = Depends(require_role("admin")),
) -> StreamingResponse:
    """Stream every matching entry (newest first) as CSV or a JSON array.

    DB-5: applies the same ``action`` / ``actor`` / ``resource_type`` / ``namespace`` filters
    as the list, has no row cap unless ``limit`` is given, and reads in keyset pages, so a
    compliance export of any size neither builds in memory nor holds a long transaction.
    """
    scope = _audit_scope(principal, namespace)
    pages = ctx.sessions.iter_audit_logs(
        action=action,
        actor_email=actor,
        resource_type=resource_type,
        namespaces=scope,
        page_size=_EXPORT_PAGE_ROWS,
        max_rows=limit,
    )

    async def csv_stream() -> AsyncIterator[str]:
        yield _csv_line(_CSV_COLUMNS)
        async for page in pages:
            yield "".join(_csv_line(_csv_row(r)) for r in page)

    async def json_stream() -> AsyncIterator[str]:
        yield "["
        first = True
        async for page in pages:
            for r in page:
                yield ("\n" if first else ",\n") + json.dumps(r.model_dump(mode="json"))
                first = False
        yield "\n]\n" if not first else "]\n"

    if format == "json":
        return StreamingResponse(
            json_stream(),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="voiceplane-audit-logs.json"'},
        )
    return StreamingResponse(
        csv_stream(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="voiceplane-audit-logs.csv"'},
    )
