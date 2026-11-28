"""RFC 7643 / 7644 SCIM 2.0 User Provisioning & Deprovisioning endpoints (/scim/v2/*)."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from voiceplane_common.auth import constant_time_compare
from voiceplane_common.models import UserResponse

from voiceplane_gateway.auth_service import (
    Principal,
    enforce_registered_namespace,
    is_reserved_system_namespace,
    revoke_user_sessions,
)
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import decode_cursor, encode_cursor
from voiceplane_gateway.deps import get_ctx
from voiceplane_gateway.routes.audit import record_audit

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
# SCIM only manages identities an IdP owns (S9): never local break-glass or OAuth2 accounts.
_SCIM_MANAGED_PROVIDERS = ("scim", "saml")
_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)

router = APIRouter(prefix="/scim/v2", tags=["scim"])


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
                list(db_tok.allowedNamespaces),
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
    """A SCIM request that cannot be applied faithfully (returned as 400 with ``scim_type``)."""

    def __init__(self, detail: str, scim_type: str = "invalidValue") -> None:
        super().__init__(detail)
        self.scim_type = scim_type


def _in_scope(principal: Principal, namespaces: list[str]) -> bool:
    scope = principal.allowed_namespaces
    return "*" in scope or (bool(namespaces) and all(ns in scope for ns in namespaces))


def _scim_target_error(principal: Principal, target: Any) -> JSONResponse | None:
    """Refuse accounts this SCIM token may not touch (S9). 404 hides out-of-scope users."""
    if target is None:
        return _scim_error(404, "User not found")
    if target.role == "system_admin":
        return _scim_error(403, "SCIM cannot modify cluster system_admin accounts")
    if target.auth_provider not in _SCIM_MANAGED_PROVIDERS:
        return _scim_error(
            403, "SCIM can only manage IdP-provisioned accounts (not local or OAuth2 users)"
        )
    if not _in_scope(principal, target.parsed_namespaces()):
        return _scim_error(404, "User not found")
    return None


def _scim_default_namespace(ctx: GatewayContext, principal: Principal) -> str:
    default_ns = ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
    if _in_scope(principal, [default_ns]) or not principal.allowed_namespaces:
        return default_ns
    return principal.allowed_namespaces[0]


async def _validate_scim_namespaces(
    ctx: GatewayContext, principal: Principal, namespaces: list[str]
) -> None:
    """Entitlements must be live tenant namespaces inside the token's scope (S9)."""
    for ns in namespaces:
        if ns == "*" or is_reserved_system_namespace(ns):
            raise _ScimInvalidValue(f"Entitlement '{ns}' is not an assignable namespace")
        try:
            await enforce_registered_namespace(ctx, ns)
        except HTTPException as exc:
            raise _ScimInvalidValue(f"Entitlement '{ns}' is not a registered namespace") from exc
        if not _in_scope(principal, [ns]):
            raise _ScimInvalidValue(f"This SCIM token may not grant namespace '{ns}'")


def _valid_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    if len(candidate) > 254 or not _EMAIL_RE.match(candidate):
        return None
    return candidate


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


def _email_from_emails(emails: Any) -> str | None:
    if isinstance(emails, list):
        for entry in emails:
            if isinstance(entry, dict) and entry.get("primary") and entry.get("value"):
                return _valid_email(entry["value"])
        for entry in emails:
            if isinstance(entry, dict) and entry.get("value"):
                return _valid_email(entry["value"])
    return None


def _extract_scim_email(body: dict[str, Any]) -> str | None:
    raw = body.get("userName")
    if raw is not None:
        return _valid_email(raw)
    return _email_from_emails(body.get("emails"))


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


def _parse_scim_roles(value: Any) -> str:
    """A role value (string, ``{"value": ...}`` or a list of them); unknown roles are a 400."""
    entries = value if isinstance(value, list) else [value]
    for entry in entries:
        raw = entry.get("value") if isinstance(entry, dict) else entry
        val = str(raw or "").strip().lower()
        if not val:
            continue
        if val not in _ALLOWED_SCIM_ROLES:
            raise _ScimInvalidValue(
                f"Unsupported role '{val}' (allowed: {', '.join(sorted(_ALLOWED_SCIM_ROLES))})"
            )
        return val
    raise _ScimInvalidValue("roles must contain a role value")


def _extract_scim_role(body: dict[str, Any], default_role: str) -> str:
    roles = body.get("roles")
    if roles in (None, []):
        return default_role
    return _parse_scim_roles(roles)


def _parse_scim_entitlements(value: Any) -> list[str]:
    entries = value if isinstance(value, list) else [value]
    ns_list: list[str] = []
    for e in entries:
        raw = e.get("value") if isinstance(e, dict) else e
        val = str(raw or "").strip()
        if val:
            ns_list.append(val)
    if not ns_list:
        raise _ScimInvalidValue("entitlements must contain at least one namespace")
    return list(dict.fromkeys(ns_list))


def _extract_scim_namespaces(body: dict[str, Any], default_ns: str) -> list[str]:
    entitlements = body.get("entitlements")
    if entitlements in (None, []):
        return [default_ns]
    return _parse_scim_entitlements(entitlements)


_CORE_USER_PREFIX = SCHEMA_USER.lower() + ":"
# `emails[type eq "work"].value`, `roles[primary eq "True"].value`: Voiceplane holds a single
# email and role, so any value filter on those multi-valued attributes targets that one value.
_FILTERED_VALUE_PATH_RE = re.compile(r"^(emails|roles|entitlements)\[[^\]]+\](?:\.value)?$")


def _normalize_patch_path(raw: Any) -> str:
    path = str(raw or "").strip().lower()
    if path.startswith(_CORE_USER_PREFIX):
        path = path[len(_CORE_USER_PREFIX):]
    m = _FILTERED_VALUE_PATH_RE.match(path)
    if m:
        return m.group(1)
    if path in ("emails.value", "roles.value", "entitlements.value"):
        return path.split(".", 1)[0]
    return path


def _split_name(full_name: str, email: str) -> tuple[str, str]:
    parts = (full_name or "").strip().split(" ", 1)
    given = parts[0] if parts and parts[0] else email.split("@", 1)[0]
    return given, parts[1] if len(parts) > 1 else ""


def _text_value(value: Any, attribute: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _ScimInvalidValue(f"'{attribute}' must be a non-empty string")
    return value.strip()


def _patch_changes(
    ops: list[Any],
    *,
    current_name: str,
    current_email: str,
    default_role: str,
    default_ns: str,
) -> dict[str, Any]:
    """Fold RFC 7644 §3.5.2 PatchOp operations into ``update_scim_user`` keyword arguments.

    Every operation is either applied or rejected (S10): an unknown or missing ``op`` is
    ``invalidSyntax``, an unsupported path is ``invalidPath``, a bad value is ``invalidValue``
    and removing a required attribute is ``mutability``. Nothing is silently dropped, so the
    IdP never believes a change happened that did not.
    """
    changes: dict[str, Any] = {}
    given, family = _split_name(current_name, current_email)
    name_parts_changed = False

    def apply(path: str, value: Any, action: str) -> None:
        nonlocal given, family, name_parts_changed
        if action == "remove":
            if path == "active":
                changes["is_active"] = False
            elif path == "roles":
                changes["role"] = default_role
            elif path == "entitlements":
                changes["allowed_namespaces"] = [default_ns]
            elif path == "externalid":
                changes["external_id"] = ""
            elif path in _SETTABLE_PATHS:
                raise _ScimInvalidValue(
                    f"'{path}' is required and cannot be removed", scim_type="mutability"
                )
            else:
                raise _ScimInvalidValue(f"Unsupported PATCH path '{path}'", "invalidPath")
            return
        if path == "active":
            changes["is_active"] = _parse_scim_bool(value, "active")
        elif path in ("displayname", "name.formatted"):
            changes["name"] = _text_value(value, path)
        elif path == "name.givenname":
            given, name_parts_changed = _text_value(value, path), True
        elif path == "name.familyname":
            family = value.strip() if isinstance(value, str) else ""
            name_parts_changed = True
        elif path == "name":
            if not isinstance(value, dict):
                raise _ScimInvalidValue("'name' must be an object")
            for key, sub in value.items():
                apply(f"name.{str(key).lower()}", sub, action)
        elif path == "username":
            email = _valid_email(value)
            if email is None:
                raise _ScimInvalidValue("userName must be a valid email address")
            changes["email"] = email
        elif path == "emails":
            email = (
                _valid_email(value)
                if isinstance(value, str)
                else _email_from_emails(value if isinstance(value, list) else [value])
            )
            if email is None:
                raise _ScimInvalidValue("emails must contain a valid email address")
            changes["email"] = email
        elif path == "externalid":
            changes["external_id"] = "" if value is None else str(value).strip()
        elif path == "roles":
            changes["role"] = _parse_scim_roles(value)
        elif path == "entitlements":
            changes["allowed_namespaces"] = _parse_scim_entitlements(value)
        else:
            raise _ScimInvalidValue(f"Unsupported PATCH path '{path}'", "invalidPath")

    for op in ops:
        if not isinstance(op, dict):
            raise _ScimInvalidValue("Each PATCH operation must be an object", "invalidSyntax")
        raw_action = op.get("op")
        action = str(raw_action or "").strip().lower()
        if action not in ("add", "replace", "remove"):
            raise _ScimInvalidValue(
                "PATCH 'op' must be one of add, replace or remove", "invalidSyntax"
            )
        path = _normalize_patch_path(op.get("path"))
        val = op.get("value")
        if path:
            apply(path, val, action)
        elif action == "remove":
            raise _ScimInvalidValue("A 'remove' operation requires a path", "noTarget")
        elif isinstance(val, dict):
            for key, sub in val.items():
                apply(_normalize_patch_path(key), sub, action)
        else:
            raise _ScimInvalidValue(
                "A PATCH operation without a path needs an object value", "invalidSyntax"
            )

    if name_parts_changed and "name" not in changes:
        changes["name"] = f"{given} {family}".strip()
    return changes


_SETTABLE_PATHS = frozenset(
    {
        "displayname",
        "name",
        "name.formatted",
        "name.givenname",
        "name.familyname",
        "username",
        "emails",
    }
)


# ---------- Discovery Endpoints ----------


@router.get("/ServiceProviderConfig")
async def scim_service_provider_config(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = get_ctx(request)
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
    ctx = get_ctx(request)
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
                    "description": "Voiceplane Control Plane User Account",
                    "schema": SCHEMA_USER,
                }
            ],
        }
    )


@router.get("/Schemas")
async def scim_schemas(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    ctx = get_ctx(request)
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


async def _read_scim_json(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        body = await request.json()
    except Exception:
        return None, _scim_error(400, "Invalid SCIM JSON payload", scim_type="invalidSyntax")
    if not isinstance(body, dict):
        return None, _scim_error(
            400, "SCIM request body must be a JSON object", scim_type="invalidSyntax"
        )
    return body, None


@router.get("/Users")
async def scim_list_users(
    request: Request,
    filter: str | None = Query(default=None),
    startIndex: int = Query(default=1),
    count: int = Query(default=100),
    cursor: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    """List IdP-managed users visible to this token.

    DB-6: the tenant scope (every namespace of the user inside the token's namespaces) is
    evaluated in SQL, so a scoped token pages through all of its users with an exact
    ``totalResults`` instead of filtering the first 10,000 in Python. Paging is by
    ``startIndex``/``count`` (RFC 7644) or, with ``cursor`` (RFC 9865; send an empty value
    to start), by keyset with ``nextCursor`` in the response.
    """
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")
    # RFC 7644 §3.4.2.4: out-of-range values are clamped, not rejected.
    startIndex = max(1, startIndex)
    count = min(max(0, count), 200)
    after = None
    if cursor:
        try:
            after = decode_cursor(cursor)
        except ValueError:
            return _scim_error(400, "Invalid pagination cursor", scim_type="invalidCursor")

    email_filter: str | None = None
    ext_filter: str | None = None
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
            email_filter = val
        elif attr == "externalid":
            ext_filter = val
        else:
            return _scim_error(
                400, f"Unsupported filter attribute '{attr}'", scim_type="invalidFilter"
            )

    # Only IdP-managed accounts inside this token's tenants are visible (S9).
    wildcard = "*" in principal.allowed_namespaces
    page, total = await ctx.sessions.list_users_paginated(
        email=email_filter,
        external_id=ext_filter,
        auth_providers=_SCIM_MANAGED_PROVIDERS,
        offset=startIndex - 1,
        limit=max(1, count),
        scope=None if wildcard else principal.allowed_namespaces,
        exclude_roles=None if wildcard else ("system_admin",),
        after=after,
    )
    scanned = page
    if not wildcard:
        # Defence in depth: the SQL scope predicate already applied exactly this rule.
        page = [
            u
            for u in page
            if u.role != "system_admin" and _in_scope(principal, u.allowedNamespaces)
        ]
    if count == 0:
        page = scanned = []
    base_url = ctx.settings.resolved_scim_base_url()
    body: dict[str, Any] = {
        "schemas": [SCHEMA_LIST],
        "totalResults": total,
        "itemsPerPage": len(page),
        "startIndex": startIndex,
        "Resources": [_user_to_scim(u, base_url) for u in page],
    }
    if cursor is not None:
        body.pop("startIndex")
        if scanned and len(scanned) >= count:
            body["nextCursor"] = encode_cursor(scanned[-1].createdAt, scanned[-1].id)
    return _scim_response(body)


@router.get("/Users/{user_id}")
async def scim_get_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")
    row = await ctx.sessions.get_user_by_id(user_id)
    target_err = _scim_target_error(principal, row)
    if target_err is not None or row is None:
        # Never confirm that an unmanaged or out-of-scope account exists.
        return _scim_error(404, f"User '{user_id}' not found")
    return _scim_response(_user_to_scim(row.to_response(), ctx.settings.resolved_scim_base_url()))


@router.post("/Users")
async def scim_create_user(
    request: Request,
    authorization: str | None = Header(default=None),
) -> JSONResponse:
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    body, body_err = await _read_scim_json(request)
    if body_err is not None or body is None:
        return body_err or _scim_error(400, "Invalid SCIM payload", scim_type="invalidSyntax")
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
    external_id = str(body["externalId"]).strip() if body.get("externalId") else None
    try:
        role = _extract_scim_role(body, ctx.settings.scim_default_role)
        namespaces = _extract_scim_namespaces(body, _scim_default_namespace(ctx, principal))
        await _validate_scim_namespaces(ctx, principal, namespaces)
        is_active = _parse_scim_bool(body.get("active", True), "active")
    except _ScimInvalidValue as exc:
        return _scim_error(400, str(exc), scim_type=exc.scim_type)

    try:
        created = await ctx.sessions.create_scim_user(
            email=email,
            name=name,
            role=role,
            allowed_namespaces=namespaces,
            external_id=external_id,
            is_active=is_active,
        )
    except IntegrityError:
        return _scim_error(409, f"User '{email}' already exists", scim_type="uniqueness")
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
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    target_err = _scim_target_error(principal, target)
    if target_err is not None or target is None:
        return target_err or _scim_error(404, f"User '{user_id}' not found")

    body, body_err = await _read_scim_json(request)
    if body_err is not None or body is None:
        return body_err or _scim_error(400, "Invalid SCIM payload", scim_type="invalidSyntax")
    has_email = body.get("userName") is not None or bool(body.get("emails"))
    email = _extract_scim_email(body) if has_email else target.email
    if not email:
        return _scim_error(400, "userName must be a valid email address", "invalidValue")
    name = _extract_scim_name(body, email)
    external_id = str(body["externalId"]).strip() if body.get("externalId") else target.external_id
    try:
        role = _extract_scim_role(body, target.role)
        namespaces = (
            _extract_scim_namespaces(body, _scim_default_namespace(ctx, principal))
            if "entitlements" in body
            else None
        )
        if namespaces is not None:
            await _validate_scim_namespaces(ctx, principal, namespaces)
        is_active = _parse_scim_bool(body.get("active", target.is_active), "active")
    except _ScimInvalidValue as exc:
        return _scim_error(400, str(exc), scim_type=exc.scim_type)

    try:
        updated = await ctx.sessions.update_scim_user(
            user_id,
            email=email,
            name=name,
            role=role,
            is_active=is_active,
            external_id=external_id,
            allowed_namespaces=namespaces,
            default_namespace=_scim_default_namespace(ctx, principal),
        )
    except (ValueError, IntegrityError) as exc:
        return _scim_error(409, str(exc), scim_type="uniqueness")

    if updated is None:
        return _scim_error(404, f"User '{user_id}' not found")
    if target.is_active and not updated.isActive:
        await revoke_user_sessions(ctx, updated.id)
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
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    target_err = _scim_target_error(principal, target)
    if target_err is not None or target is None:
        return target_err or _scim_error(404, f"User '{user_id}' not found")

    body, body_err = await _read_scim_json(request)
    if body_err is not None or body is None:
        return body_err or _scim_error(400, "Invalid SCIM payload", scim_type="invalidSyntax")
    ops = body.get("Operations") or body.get("operations")
    if not isinstance(ops, list):
        return _scim_error(
            400, "SCIM PatchOp requires an 'Operations' array", scim_type="invalidSyntax"
        )

    default_ns = _scim_default_namespace(ctx, principal)
    try:
        changes = _patch_changes(
            ops,
            current_name=target.name,
            current_email=target.email,
            default_role=ctx.settings.scim_default_role,
            default_ns=default_ns,
        )
        if "allowed_namespaces" in changes:
            await _validate_scim_namespaces(ctx, principal, changes["allowed_namespaces"])
    except _ScimInvalidValue as exc:
        return _scim_error(400, str(exc), scim_type=exc.scim_type)

    try:
        updated = await ctx.sessions.update_scim_user(
            user_id, **changes, default_namespace=default_ns
        )
    except (ValueError, IntegrityError) as exc:
        return _scim_error(409, str(exc), scim_type="uniqueness")

    if updated is None:
        return _scim_error(404, f"User '{user_id}' not found")
    if target.is_active and not updated.isActive:
        await revoke_user_sessions(ctx, updated.id)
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
    ctx = get_ctx(request)
    principal, err = await _authenticate_scim(ctx, authorization)
    if err is not None or principal is None:
        return err or _scim_error(401, "Unauthorized")

    target = await ctx.sessions.get_user_by_id(user_id)
    target_err = _scim_target_error(principal, target)
    if target_err is not None or target is None:
        return target_err or _scim_error(404, f"User '{user_id}' not found")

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
