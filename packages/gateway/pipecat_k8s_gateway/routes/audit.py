"""Immutable audit logging routes: filterable query + CSV/JSON compliance export."""

from __future__ import annotations

import csv
import io
import json
import logging
from typing import Any

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import Response
from pipecat_k8s_common.models import AuditLogResponse

from pipecat_k8s_gateway.auth_service import Principal, authenticate_private
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.rate_limit import client_ip

siem_logger = logging.getLogger("pipecat_k8s_gateway.audit")

router = APIRouter(prefix="/v1", tags=["audit"])

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    """Neutralise spreadsheet formulas in exported cells (M10, OWASP CSV injection)."""
    text = str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_PREFIXES) else text


async def record_audit(
    ctx: GatewayContext,
    request: Request,
    principal: Principal | None,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
) -> AuditLogResponse:
    """Persist an append-only audit record and emit structured JSON to SIEM stdout."""
    actor_email = principal.email if principal else "anonymous"
    actor_role = principal.role if principal else "none"
    auth_type = principal.auth_type if principal else "none"
    ip = client_ip(request)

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
                "ip": entry.ipAddress,
                "outcome": entry.outcome,
                "details": entry.details,
            }
        )
    )
    return entry


@router.get("/audit-logs", response_model=list[AuditLogResponse])
async def list_audit_logs(
    request: Request,
    action: str | None = Query(default=None),
    actor: str | None = Query(default=None),
    resource_type: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=2000),
    authorization: str | None = Header(default=None),
) -> list[AuditLogResponse]:
    ctx: GatewayContext = request.app.state.ctx
    await authenticate_private(ctx, request, authorization, min_role="system_admin")
    return await ctx.sessions.list_audit_logs(
        action=action, actor_email=actor, resource_type=resource_type, limit=limit
    )


@router.get("/audit-logs/export")
async def export_audit_logs(
    request: Request,
    format: str = Query(default="csv", pattern=r"^(csv|json)$"),
    limit: int = Query(default=1000, ge=1, le=10000),
    authorization: str | None = Header(default=None),
) -> Response:
    ctx: GatewayContext = request.app.state.ctx
    await authenticate_private(ctx, request, authorization, min_role="system_admin")
    rows = await ctx.sessions.list_audit_logs(limit=limit)
    if format == "json":
        payload = json.dumps([r.model_dump(mode="json") for r in rows], indent=2)
        return Response(
            content=payload,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="pipecat-audit-logs.json"'},
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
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
        ]
    )
    for r in rows:
        writer.writerow(
            [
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
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="pipecat-audit-logs.csv"'},
    )
