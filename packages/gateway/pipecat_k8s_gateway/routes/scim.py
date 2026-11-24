"""RFC 7643 / 7644 SCIM 2.0 User Provisioning & Deprovisioning endpoints (/scim/v2/*)."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pipecat_k8s_common.auth import constant_time_compare
from pipecat_k8s_common.models import UserResponse

from pipecat_k8s_gateway.auth_service import Principal
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.routes.audit import record_audit

SCIM_MEDIA_TYPE = "application/scim+json"
SCHEMA_USER = "urn:ietf:params:scim:schemas:core:2.0:User"
SCHEMA_LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCHEMA_PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
SCHEMA_ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
SCHEMA_SP_CONFIG = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"
SCHEMA_RESOURCE_TYPE = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"

_FILTER_EQ_RE = re.compile(
    r'^\s*([a-zA-Z0-9_.]+)\s+eq\s+"([^"]*)"\s*$', re.IGNORECASE
)
_ALLOWED_SCIM_ROLES = frozenset({"viewer", "operator", "admin"})

router = APIRouter(prefix="/scim/v2", tags=["scim"])


def _get_ctx(request: Request) -> GatewayContext:
    return request.app.state.ctx


def _scim_response(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(content=payload, status_code=status_code, media_type=SCIM_MEDIA_TYPE)


def _scim_error(
    status_code: int, detail: str, scim_type: str | None = None
) -> JSONResponse:
    body: dict[str, Any] = {
        "schemas": [SCHEMA_ERROR],
        "status": str(status_code),
        "detail": detail,
    }
    if scim_type:
        body["scimType"] = scim_type
    return _scim_response(body, status_code=status_code)


async def _authenticate_scim(
    ctx: GatewayContext, authorization: str | None
) -> tuple[Principal | None, JSONResponse | None]:
    if not ctx.settings.scim_enabled:
        return None, _scim_error(404, "SCIM 2.0 provisioning is disabled")
    if not authorization or not authorization.lower().startswith("bearer "):
        return None, _scim_error(401, "Missing SCIM Bearer token")
    token = authorization.split(" ", 1)[1].strip()
    if not token:
        return None, _scim_error(401, "Empty SCIM Bearer token")

    # 1. Check optional static env bearer token
    env_tok = ctx.settings.scim_bearer_token.strip()
    if env_tok and constant_time_compare(token, env_tok):
        return (
            Principal("scim-env", "scim@idp.local", "SCIM Provisioner", "admin", "scim", ["*"]),
            None,
        )

    # 2. Check DB-managed SCIM bearer tokens
    db_tok = await ctx.sessions.verify_scim_token(token)
    if db_tok is not None:
        return (
            Principal(
                db_tok.id,
                db_tok.createdBy or "scim@idp.local",
                f"SCIM ({db_tok.name})",
                "admin",
                "scim",
                ["*"],
            ),
            None,
        )

    return None, _scim_error(401, "Invalid or revoked SCIM Bearer token")


def _user_to_scim(user: UserResponse, base_url: str) -> dict[str, Any]:
    parts = (user.name or "").strip().split(" ", 1)
    given = parts[0] if parts and parts[0] else user.email.split("@", 1)[0]
    family = parts[1] if len(parts) > 1 else ""
    resource: dict[str, Any] = {
        "schemas": [SCHEMA_USER],
        "id": user.id,
        "userName": user.email,
        "displayName": user.name,
        "name": {
            "formatted": user.name,
            "givenName": given,
            "familyName": family,
        },
        "emails": [
            {
                "value": user.email,
                "type": "work",
                "primary": True,
            }
        ],
        "active": user.isActive,
        "roles": [{"value": user.role, "primary": True}],
        "entitlements": [{"value": ns, "type": "namespace"} for ns in user.allowedNamespaces],
        "meta": {
            "resourceType": "User",
            "created": user.createdAt.isoformat(),
            "location": f"{base_url.rstrip('/')}/Users/{user.id}",
        },
    }
    if user.externalId:
        resource["externalId"] = user.externalId
    return resource


class _ScimInvalidValue(ValueError):
    """A SCIM attribute value that cannot be interpreted safely (returned as 400 invalidValue)."""


def _parse_scim_bool(value: Any, attribute: str) -> bool:
    """Strict SCIM boolean parsing.

    Entra ID (non-gallery apps without ``aadOptscim062020``) sends ``"False"``/``"True"`` as
    strings. Python truthiness would turn ``"False"`` into ``True`` and silently re-activate a
    user the identity provider is offboarding, so only real booleans and the case-insensitive
    strings ``true``/``false`` are accepted; anything else is rejected.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    raise _ScimInvalidValue(f"SCIM attribute '{attribute}' must be a boolean")


def _extract_scim_email(body: dict[str, Any]) -> str | None:
    raw = body.get("userName")
    if isinstance(raw, str) and "@" in raw:
        return raw.strip().lower()
    emails = body.get("emails")
    if isinstance(emails, list):
        for entry in emails:
            if isinstance(entry, dict) and entry.get("primary") and entry.get("value"):
                return str(entry["value"]).strip().lower()
        for entry in emails:
            if isinstance(entry, dict) and entry.get("value"):
                return str(entry["value"]).strip().lower()
    return None


def _extract_scim_name(body: dict[str, Any], fallback_email: str) -> str:
    if isinstance(body.get("displayName"), str) and body["displayName"].strip():
        return body["displayName"].strip()
    name_obj = body.get("name")
    if isinstance(name_obj, dict):
        if isinstance(name_obj.get("formatted"), str) and name_obj["formatted"].strip():
            return name_obj["formatted"].strip()
        given = str(name_obj.get("givenName") or "").strip()
        family = str(name_obj.get("familyName") or "").strip()
        combined = f"{given} {family}".strip()
        if combined:
            return combined
    return fallback_email.split("@", 1)[0]


def _extract_scim_role(body: dict[str, Any], default_role: str) -> str:
    roles = body.get("roles")
    if isinstance(roles, list):
        for entry in roles:
            val = (
                str(entry.get("value") or "").strip().lower()
                if isinstance(entry, dict)
                else str(entry).strip().lower()
            )
            if val in _ALLOWED_SCIM_ROLES:
                return val
    return default_role


def _extract_scim_namespaces(body: dict[str, Any], default_ns: str) -> list[str]:
    entitlements = body.get("entitlements")
    if isinstance(entitlements, list):
        ns_list = [
            str(e.get("value") or "").strip()
            for e in entitlements
            if isinstance(e, dict) and str(e.get("value") or "").strip() and e.get("value") != "*"
        ]
        if ns_list:
            return list(dict.fromkeys(ns_list))
    return [default_ns]


# ---------- Discovery Endpoints ----------


@router.get("/ServiceProviderConfig")
async def scim_service_provider_config(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = _get_ctx(request)
    _, err = await _authenticate_scim(ctx, authorization)
    if err is not None:
        return err
    return _scim_response(
        {
            "schemas": [SCHEMA_SP_CONFIG],
            "documentationUri": "https://datatracker.ietf.org/doc/html/rfc7644",
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": 200},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "OAuth Bearer Token",
                    "description": "Authentication scheme using a SCIM Bearer token",
                    "primary": True,
                }
            ],
        }
    )


@router.get("/ResourceTypes")
async def scim_resource_types(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = _get_ctx(request)
    _, err = await _authenticate_scim(ctx, authorization)
    if err is not None:
        return err
    return _scim_response(
        {
            "schemas": [SCHEMA_LIST],
            "totalResults": 1,
            "itemsPerPage": 1,
            "startIndex": 1,
            "Resources": [
                {
                    "schemas": [SCHEMA_RESOURCE_TYPE],
                    "id": "User",
                    "name": "User",
                    "endpoint": "/Users",
                    "description": "Pipecat Control Plane User Account",
                    "schema": SCHEMA_USER,
                }
            ],
        }
    )


@router.get("/Schemas")
async def scim_schemas(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = _get_ctx(request)
    _, err = await _authenticate_scim(ctx, authorization)
    if err is not None:
        return err
    return _scim_response(
        {
            "schemas": [SCHEMA_LIST],
            "totalResults": 1,
            "itemsPerPage": 1,
            "startIndex": 1,
            "Resources": [
                {
                    "id": SCHEMA_USER,
                    "name": "User",
                    "description": "User Account",
                }
            ],
        }
    )


# ---------- Users Provisioning & Deprovisioning ----------


@router.get("/Users")
async def scim_list_users(
    request: Request,
    filter: str | None = Query(default=None),
    startIndex: int = Query(default=1, ge=1),
    count: int = Query(default=100, ge=1, le=200),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    _, err = await _authenticate_scim(ctx, authorization)
    if err is not None:
        return err

    users = await ctx.sessions.list_users()
    if filter:
        m = _FILTER_EQ_RE.match(filter)
        if not m:
            return _scim_error(
                400,
                "Unsupported SCIM filter (use userName/externalId/emails.value eq \"...\")",
                scim_type="invalidFilter",
            )
        attr, val = m.group(1).lower(), m.group(2).strip().lower()
        if attr in ("username", "emails.value", "email"):
            users = [u for u in users if u.email.lower() == val]
        elif attr == "externalid":
            users = [u for u in users if (u.externalId or "").lower() == val]
        else:
            return _scim_error(
                400, f"Unsupported filter attribute '{attr}'", scim_type="invalidFilter"
            )

    total = len(users)
    page = users[startIndex - 1 : startIndex - 1 + count]
    base_url = ctx.settings.resolved_scim_base_url()
    return _scim_response(
        {
            "schemas": [SCHEMA_LIST],
            "totalResults": total,
            "itemsPerPage": len(page),
            "startIndex": startIndex,
            "Resources": [_user_to_scim(u, base_url) for u in page],
        }
    )


@router.get("/Users/{user_id}")
async def scim_get_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    _, err = await _authenticate_scim(ctx, authorization)
    if err is not None:
        return err
    row = await ctx.sessions.get_user_by_id(user_id)
    if row is None:
        return _scim_error(404, f"User '{user_id}' not found")
    return _scim_response(_user_to_scim(row.to_response(), ctx.settings.resolved_scim_base_url()))


@router.post("/Users")
async def scim_create_user(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    body: dict[str, Any] = await request.json()
    email = _extract_scim_email(body)
    if not email:
        return _scim_error(
            400,
            "SCIM User requires a valid email in userName or emails",
            scim_type="invalidValue",
        )

    existing = await ctx.sessions.get_user_by_email(email)
    if existing is not None:
        return _scim_error(409, f"User '{email}' already exists", scim_type="uniqueness")

    name = _extract_scim_name(body, email)
    role = _extract_scim_role(body, ctx.settings.scim_default_role)
    default_ns = ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
    namespaces = _extract_scim_namespaces(body, default_ns)
    external_id = str(body["externalId"]).strip() if body.get("externalId") else None
    try:
        is_active = _parse_scim_bool(body.get("active", True), "active")
    except _ScimInvalidValue as exc:
        return _scim_error(400, str(exc), scim_type="invalidValue")

    created = await ctx.sessions.create_scim_user(
        email=email,
        name=name,
        role=role,
        allowed_namespaces=namespaces,
        external_id=external_id,
        is_active=is_active,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="scim.user_create",
        resource_type="user",
        resource_id=created.email,
        details={
            "userId": created.id,
            "role": created.role,
            "isActive": created.isActive,
            "externalId": created.externalId,
        },
    )
    return _scim_response(
        _user_to_scim(created, ctx.settings.resolved_scim_base_url()), status_code=201
    )


@router.put("/Users/{user_id}")
async def scim_replace_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = _get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    if target is None:
        return _scim_error(404, f"User '{user_id}' not found")
    if target.role == "system_admin":
        return _scim_error(403, "SCIM cannot modify cluster system_admin accounts")

    body: dict[str, Any] = await request.json()
    email = _extract_scim_email(body) or target.email
    name = _extract_scim_name(body, email)
    role = _extract_scim_role(body, target.role)
    default_ns = ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
    namespaces = (
        _extract_scim_namespaces(body, default_ns)
        if "entitlements" in body
        else None
    )
    external_id = str(body["externalId"]).strip() if body.get("externalId") else target.external_id
    try:
        is_active = _parse_scim_bool(body.get("active", target.is_active), "active")
    except _ScimInvalidValue as exc:
        return _scim_error(400, str(exc), scim_type="invalidValue")

    try:
        updated = await ctx.sessions.update_scim_user(
            user_id,
            email=email,
            name=name,
            role=role,
            is_active=is_active,
            external_id=external_id,
            allowed_namespaces=namespaces,
        )
    except ValueError as exc:
        return _scim_error(409, str(exc), scim_type="uniqueness")

    assert updated is not None
    await record_audit(
        ctx,
        request,
        principal,
        action="scim.user_update",
        resource_type="user",
        resource_id=updated.email,
        details={"userId": updated.id, "role": updated.role, "isActive": updated.isActive},
    )
    return _scim_response(_user_to_scim(updated, ctx.settings.resolved_scim_base_url()))


@router.patch("/Users/{user_id}")
async def scim_patch_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """RFC 7644 PatchOp support (Okta/Entra deprovisioning via active=false, name/role sync)."""
    ctx = _get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    if target is None:
        return _scim_error(404, f"User '{user_id}' not found")
    if target.role == "system_admin":
        return _scim_error(403, "SCIM cannot modify cluster system_admin accounts")

    body: dict[str, Any] = await request.json()
    ops = body.get("Operations") or body.get("operations")
    if not isinstance(ops, list):
        return _scim_error(
            400, "SCIM PatchOp requires an 'Operations' array", scim_type="invalidSyntax"
        )

    new_email: str | None = None
    new_name: str | None = None
    new_role: str | None = None
    new_active: bool | None = None
    new_ext_id: str | None = None
    new_ns: list[str] | None = None

    for op in ops:
        if not isinstance(op, dict):
            continue
        action = str(op.get("op") or "replace").strip().lower()
        path = str(op.get("path") or "").strip().lower()
        val = op.get("value")
        if action not in ("add", "replace", "remove"):
            continue

        if not path and isinstance(val, dict):
            if "active" in val:
                try:
                    new_active = _parse_scim_bool(val["active"], "active")
                except _ScimInvalidValue as exc:
                    return _scim_error(400, str(exc), scim_type="invalidValue")
            if "displayName" in val and isinstance(val["displayName"], str):
                new_name = val["displayName"].strip()
            if "userName" in val and isinstance(val["userName"], str) and "@" in val["userName"]:
                new_email = val["userName"].strip().lower()
            if "externalId" in val and val["externalId"] is not None:
                new_ext_id = str(val["externalId"]).strip()
            if "roles" in val:
                new_role = _extract_scim_role(val, target.role)
            if "entitlements" in val:
                default_ns = (
                    ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
                )
                new_ns = _extract_scim_namespaces(val, default_ns)
        elif path == "active":
            if action == "remove":
                new_active = False
            else:
                try:
                    new_active = _parse_scim_bool(val, "active")
                except _ScimInvalidValue as exc:
                    return _scim_error(400, str(exc), scim_type="invalidValue")
        elif path in ("displayname", "name.formatted"):
            if isinstance(val, str) and val.strip():
                new_name = val.strip()
        elif path == "username":
            if isinstance(val, str) and "@" in val:
                new_email = val.strip().lower()
        elif path == "externalid":
            if val is not None:
                new_ext_id = str(val).strip()
        elif path == "roles":
            new_role = _extract_scim_role({"roles": val}, target.role)
        elif path == "entitlements":
            default_ns = (
                ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
            )
            new_ns = _extract_scim_namespaces({"entitlements": val}, default_ns)

    try:
        updated = await ctx.sessions.update_scim_user(
            user_id,
            email=new_email,
            name=new_name,
            role=new_role,
            is_active=new_active,
            external_id=new_ext_id,
            allowed_namespaces=new_ns,
        )
    except ValueError as exc:
        return _scim_error(409, str(exc), scim_type="uniqueness")

    assert updated is not None
    await record_audit(
        ctx,
        request,
        principal,
        action="scim.user_patch",
        resource_type="user",
        resource_id=updated.email,
        details={
            "userId": updated.id,
            "role": updated.role,
            "isActive": updated.isActive,
        },
    )
    return _scim_response(_user_to_scim(updated, ctx.settings.resolved_scim_base_url()))


@router.delete("/Users/{user_id}")
async def scim_delete_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> Response:
    ctx = _get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    if target is None:
        return _scim_error(404, f"User '{user_id}' not found")
    if target.role == "system_admin":
        return _scim_error(403, "SCIM cannot delete cluster system_admin accounts")

    await ctx.sessions.delete_user(user_id)
    await record_audit(
        ctx,
        request,
        principal,
        action="scim.user_delete",
        resource_type="user",
        resource_id=target.email,
        details={"userId": user_id},
    )
    return Response(status_code=204)
