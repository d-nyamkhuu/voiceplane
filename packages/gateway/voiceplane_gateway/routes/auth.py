"""OAuth2/OIDC + Local Auth, User Management (RBAC), and API Key CRUD routes."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from voiceplane_common.auth import hash_password, verify_password
from voiceplane_common.constants import ROLE_LEVEL
from voiceplane_common.models import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyResponse,
    AuthConfigResponse,
    ChangePasswordRequest,
    LocalLoginRequest,
    ScimTokenCreatedResponse,
    ScimTokenCreateRequest,
    ScimTokenResponse,
    UserCreateRequest,
    UserResponse,
    UserUpdateRequest,
)

from voiceplane_gateway.auth_service import (
    OAUTH_STATE_COOKIE_NAME,
    Principal,
    api_key_owner_for,
    authenticate_private,
    build_oauth2_authorize_redirect,
    can_manage_scoped_resource,
    enforce_registered_namespace,
    enforce_role_ceiling,
    enforce_workload_namespace,
    exchange_oauth2_callback,
    map_oidc_groups,
    mint_user_jwt,
    resolve_and_validate_namespaces,
    revoke_user_jwt,
    revoke_user_sessions,
    session_cookie_name,
)
from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.db import decode_cursor, encode_cursor
from voiceplane_gateway.deps import get_ctx
from voiceplane_gateway.rate_limit import client_ip, enforce_rate_limit
from voiceplane_gateway.routes.audit import record_audit
from voiceplane_gateway.saml import (
    SAML_REQUEST_COOKIE_NAME,
    SAML_REQUEST_TTL_SECONDS,
    build_authn_request_redirect,
    build_sp_metadata_xml,
    validate_saml_response,
)

router = APIRouter(tags=["auth"])
_DUMMY_PASSWORD_HASH = hash_password("voiceplane-dummy-timing-equalizer")


def _is_local_account(auth_provider: str | None) -> bool:
    """Rows written before ``auth_provider`` existed (NULL/empty) are local accounts."""
    return (auth_provider or "local") == "local"


def _set_session_cookie(response: Response, ctx: GatewayContext, token: str) -> None:
    response.set_cookie(
        key=session_cookie_name(ctx),
        value=token,
        max_age=ctx.settings.jwt_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=ctx.settings.cookie_secure,
        path="/",
    )


# ---------- Auth Config, Local Login, OAuth2 / OIDC ----------


@router.get("/auth/config", response_model=AuthConfigResponse)
async def auth_config(request: Request) -> AuthConfigResponse:
    ctx = get_ctx(request)
    cfg = ctx.settings
    return AuthConfigResponse(
        authMode=cfg.auth_mode,
        authRequired=cfg.auth_mode == "enforced",
        localLoginEnabled=cfg.local_auth_enabled,
        oauth2Enabled=cfg.oauth2_enabled,
        oauth2ProviderName=cfg.oauth2_provider_name if cfg.oauth2_enabled else None,
        oauth2LoginUrl="/auth/oauth2/login" if cfg.oauth2_enabled else None,
        samlEnabled=cfg.saml_enabled,
        samlProviderName=cfg.saml_provider_name if cfg.saml_enabled else None,
        samlLoginUrl="/auth/saml/login" if cfg.saml_enabled else None,
        samlMetadataUrl=cfg.resolved_saml_sp_entity_id(),
        samlAcsUrl=cfg.resolved_saml_acs_url(),
        scimEnabled=cfg.scim_enabled,
        scimBaseUrl=cfg.resolved_scim_base_url() if cfg.scim_enabled else None,
        gatewayPublicUrl=cfg.gateway_public_url.rstrip("/") if cfg.gateway_public_url else None,
    )


@router.post("/auth/login")
async def local_login(req: LocalLoginRequest, request: Request) -> JSONResponse:
    ctx = get_ctx(request)
    if not ctx.settings.local_auth_enabled:
        raise HTTPException(status_code=403, detail="Local password login is disabled")

    await enforce_rate_limit(
        ctx.redis,
        bucket="login",
        identifier=client_ip(request),
        limit_per_minute=ctx.settings.rate_limit_login_rpm,
    )
    await enforce_rate_limit(
        ctx.redis,
        bucket="login_email",
        identifier=req.email.strip().lower(),
        limit_per_minute=ctx.settings.rate_limit_login_rpm,
    )

    user = await ctx.sessions.get_user_by_email(req.email)
    # Only local accounts sign in with a password. Always run scrypt off the event loop
    # (using a dummy hash for missing/non-local accounts) to avoid blocking & timing leaks.
    is_local = user is not None and _is_local_account(user.auth_provider)
    candidate_hash = (user.password_hash if is_local else None) or _DUMMY_PASSWORD_HASH
    password_ok = await asyncio.to_thread(verify_password, req.password, candidate_hash)
    if not is_local or user is None or not password_ok:
        await record_audit(
            ctx,
            request,
            None,
            action="auth.login_failed",
            resource_type="user",
            resource_id=req.email.strip().lower(),
            outcome="failure",
        )
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User account is disabled")

    await ctx.sessions.touch_user_login(user.id)
    principal = Principal(
        user.id, user.email, user.name, user.role, "local", user.parsed_namespaces()
    )
    await record_audit(
        ctx, request, principal, action="auth.login", resource_type="user", resource_id=user.id
    )
    token = mint_user_jwt(
        secret=ctx.settings.jwt_secret,
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        ttl=ctx.settings.jwt_ttl_seconds,
        password_hash=user.password_hash,
    )
    # The JWT travels only in the HttpOnly cookie; it is not handed to JavaScript.
    resp = JSONResponse({"user": user.to_response().model_dump(mode="json")})
    _set_session_cookie(resp, ctx, token)
    return resp


@router.post("/auth/logout")
async def logout(
    request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    """Revoke the presented session server-side, then clear the cookie."""
    ctx = get_ctx(request)
    cookie_name = session_cookie_name(ctx)
    await revoke_user_jwt(ctx, request.cookies.get(cookie_name))
    if authorization and authorization.lower().startswith("bearer "):
        await revoke_user_jwt(ctx, authorization.split(" ", 1)[1].strip())
    resp = JSONResponse({"loggedOut": True})
    resp.delete_cookie(cookie_name, path="/", secure=ctx.settings.cookie_secure)
    return resp


@router.get("/auth/me")
async def auth_me(
    request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    user_row = (
        await ctx.sessions.get_user_by_id(principal.subject)
        if principal.auth_type == "user_jwt"
        else None
    )
    auth_provider = (user_row.auth_provider or "local") if user_row else principal.auth_type
    return {
        "authenticated": principal.auth_type != "dev_open",
        "authMode": ctx.settings.auth_mode,
        "defaultNamespace": ctx.settings.agents_namespace,
        "user": {
            "id": principal.subject,
            "email": principal.email,
            "name": principal.name,
            "role": principal.role,
            "authType": principal.auth_type,
            "authProvider": auth_provider,
            "allowedNamespaces": principal.allowed_namespaces,
        },
    }


@router.post("/auth/change-password")
async def change_own_password(
    req: ChangePasswordRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    """Allow an authenticated local user to rotate their own password."""
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    user = await ctx.sessions.get_user_by_id(principal.subject)
    if user is None or not _is_local_account(user.auth_provider):
        raise HTTPException(
            status_code=400,
            detail="Password rotation is only available for local accounts",
        )
    if not await asyncio.to_thread(verify_password, req.currentPassword, user.password_hash):
        await record_audit(
            ctx,
            request,
            principal,
            action="auth.change_password",
            resource_type="user",
            resource_id=user.id,
            outcome="failure",
        )
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    await ctx.sessions.update_user(user.id, password=req.newPassword)
    await record_audit(
        ctx,
        request,
        principal,
        action="auth.change_password",
        resource_type="user",
        resource_id=user.id,
    )
    return {"changed": True}


@router.get("/auth/oauth2/login")
async def oauth2_login(request: Request) -> RedirectResponse:
    ctx = get_ctx(request)
    if not ctx.settings.oauth2_enabled:
        raise HTTPException(status_code=400, detail="OAuth2 authentication is not enabled")
    redirect_url, state = await build_oauth2_authorize_redirect(ctx)
    resp = RedirectResponse(url=redirect_url, status_code=302)
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=ctx.settings.cookie_secure,
        path="/auth/oauth2/callback",
    )
    return resp


@router.get("/auth/oauth2/callback")
async def oauth2_callback(code: str, state: str, request: Request) -> RedirectResponse:
    ctx = get_ctx(request)
    if not ctx.settings.oauth2_enabled:
        raise HTTPException(status_code=400, detail="OAuth2 authentication is not enabled")

    state_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    email, name, subject, groups = await exchange_oauth2_callback(
        ctx, code=code, state=state, state_cookie=state_cookie
    )
    cfg = ctx.settings
    resp = await _complete_sso_login(
        ctx,
        request,
        provider="oauth2",
        email=email,
        name=name,
        subject=subject,
        groups=groups,
        group_role_map=cfg.parsed_group_role_map(),
        group_ns_map=cfg.parsed_group_namespace_map(),
        default_role=cfg.oauth2_default_role,
        admin_emails=cfg.parsed_oauth2_admin_emails(),
        redirect_to="/",
    )
    resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/auth/oauth2/callback")
    return resp


async def _complete_sso_login(
    ctx: GatewayContext,
    request: Request,
    *,
    provider: str,
    link_scim: bool = False,
    email: str,
    name: str,
    subject: str,
    groups: list[str],
    group_role_map: dict[str, str],
    group_ns_map: dict[str, list[str]],
    default_role: str,
    admin_emails: list[str],
    redirect_to: str,
    audit_details: dict[str, Any] | None = None,
) -> RedirectResponse:
    """Upsert a verified OAuth2/SAML identity, audit the login and set the session cookie.

    An email collision with another account is 409; a disabled account is 403.
    """
    synced_role, synced_ns = map_oidc_groups(
        groups=groups,
        group_role_map=group_role_map,
        group_ns_map=group_ns_map,
    )
    try:
        user = await ctx.sessions.upsert_federated_user(
            provider=provider,
            link_scim=link_scim,
            email=email,
            name=name,
            subject=subject,
            default_role=default_role,
            synced_role=synced_role,
            allowed_namespaces=synced_ns,
            default_namespace=ctx.settings.agents_namespace,
            sync_role=bool(group_role_map),
            sync_namespaces=bool(group_ns_map),
            admin_emails=admin_emails,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if not user.isActive:
        raise HTTPException(status_code=403, detail="User account is disabled")

    principal = Principal(
        user.id, user.email, user.name, user.role, provider, user.allowedNamespaces
    )
    await record_audit(
        ctx,
        request,
        principal,
        action=f"auth.{provider}_login",
        resource_type="user",
        resource_id=user.id,
        details={
            "role": user.role,
            "allowedNamespaces": user.allowedNamespaces,
            **(audit_details or {}),
        },
    )
    token = mint_user_jwt(
        secret=ctx.settings.jwt_secret,
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        ttl=ctx.settings.jwt_ttl_seconds,
        password_hash=None,
    )
    resp = RedirectResponse(url=redirect_to, status_code=302)
    _set_session_cookie(resp, ctx, token)
    return resp


# ---------- Enterprise SAML 2.0 SSO ----------


@router.get("/auth/saml/metadata")
async def saml_metadata(request: Request) -> Response:
    ctx = get_ctx(request)
    xml = build_sp_metadata_xml(ctx.settings)
    return Response(content=xml, media_type="application/samlmetadata+xml")


def _safe_relay_state(relay_state: str | None) -> str | None:
    """Allow only same-origin relative paths (rejecting //, /\\, schemes, and control chars)."""
    if not relay_state:
        return None
    if not relay_state.startswith("/") or relay_state.startswith("//") or "\\" in relay_state:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in relay_state):
        return None
    parsed = urlparse(relay_state)
    if parsed.scheme or parsed.netloc:
        return None
    return relay_state


@router.get("/auth/saml/login")
async def saml_login(request: Request, relay_state: str | None = None) -> RedirectResponse:
    ctx = get_ctx(request)
    if not ctx.settings.saml_enabled:
        raise HTTPException(status_code=400, detail="SAML 2.0 authentication is not enabled")
    safe_relay = _safe_relay_state(relay_state)
    redirect_url, req_id = await build_authn_request_redirect(ctx, relay_state=safe_relay)
    resp = RedirectResponse(url=redirect_url, status_code=302)
    # Bind the AuthnRequest to this browser. The IdP returns the user with a cross-site
    # POST, so the cookie needs SameSite=None (which browsers only honour with Secure). Without
    # Secure cookies (local http dev) the attribute is omitted and browser defaults apply.
    resp.set_cookie(
        key=SAML_REQUEST_COOKIE_NAME,
        value=req_id,
        max_age=SAML_REQUEST_TTL_SECONDS,
        httponly=True,
        samesite="none" if ctx.settings.cookie_secure else None,
        secure=ctx.settings.cookie_secure,
        path="/auth/saml/acs",
    )
    return resp


@router.post("/auth/saml/acs")
async def saml_acs(request: Request) -> RedirectResponse:
    ctx = get_ctx(request)
    if not ctx.settings.saml_enabled:
        raise HTTPException(status_code=400, detail="SAML 2.0 authentication is not enabled")

    await enforce_rate_limit(
        ctx.redis,
        bucket="saml_acs",
        identifier=client_ip(request),
        limit_per_minute=ctx.settings.rate_limit_login_rpm,
    )

    raw_body = await request.body()
    if len(raw_body) > 512 * 1024:
        raise HTTPException(status_code=413, detail="SAML ACS payload too large")
    form = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=False)
    saml_response_vals = form.get("SAMLResponse") or []
    if not saml_response_vals or not saml_response_vals[0].strip():
        raise HTTPException(status_code=400, detail="Missing SAMLResponse form parameter")
    saml_response_b64 = saml_response_vals[0]
    relay_vals = form.get("RelayState") or []
    RelayState = relay_vals[0] if relay_vals else None

    assertion = await validate_saml_response(
        ctx, saml_response_b64, bound_request_id=request.cookies.get(SAML_REQUEST_COOKIE_NAME)
    )
    cfg = ctx.settings
    resp = await _complete_sso_login(
        ctx,
        request,
        provider="saml",
        link_scim=True,  # first SAML login may bind a pre-provisioned SCIM user
        email=assertion.email,
        name=assertion.name,
        subject=assertion.subject,
        groups=assertion.groups,
        group_role_map=cfg.parsed_saml_group_role_map(),
        group_ns_map=cfg.parsed_saml_group_namespace_map(),
        default_role=cfg.saml_default_role,
        admin_emails=cfg.parsed_saml_admin_emails(),
        redirect_to=_safe_relay_state(RelayState) or "/",
        audit_details={"assertionId": assertion.assertion_id},
    )
    resp.delete_cookie(
        SAML_REQUEST_COOKIE_NAME, path="/auth/saml/acs", secure=ctx.settings.cookie_secure
    )
    return resp


# ---------- SCIM 2.0 Bearer Tokens CRUD (system_admin) ----------


@router.get("/v1/admin/scim-tokens", response_model=list[ScimTokenResponse])
async def list_scim_tokens(
    request: Request, authorization: str | None = Header(default=None)
) -> list[ScimTokenResponse]:
    ctx = get_ctx(request)
    await authenticate_private(ctx, request, authorization, min_role="system_admin")
    return await ctx.sessions.list_scim_tokens()


@router.post("/v1/admin/scim-tokens", response_model=ScimTokenCreatedResponse)
async def create_scim_token(
    req: ScimTokenCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ScimTokenCreatedResponse:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="system_admin")
    default_ns = ctx.settings.scim_default_namespace.strip() or ctx.settings.agents_namespace
    requested = req.allowedNamespaces if req.allowedNamespaces is not None else [default_ns]
    scope = list(dict.fromkeys(ns.strip() for ns in requested if ns and ns.strip()))
    if not scope:
        raise HTTPException(
            status_code=400, detail="allowedNamespaces must contain at least one namespace"
        )
    if "*" in scope and len(scope) > 1:
        raise HTTPException(status_code=400, detail="'*' cannot be combined with namespaces")
    for ns in scope:
        if ns != "*":
            enforce_workload_namespace(ns)
            await enforce_registered_namespace(ctx, ns)
    created = await ctx.sessions.create_scim_token(
        name=req.name,
        created_by=principal.email,
        expires_in_days=req.expiresInDays,
        allowed_namespaces=scope,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="scim_token.create",
        resource_type="scim_token",
        resource_id=created.id,
        details={"name": created.name, "allowedNamespaces": created.allowedNamespaces},
    )
    return created


@router.delete("/v1/admin/scim-tokens/{token_id}", response_model=ScimTokenResponse)
async def revoke_scim_token(
    token_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ScimTokenResponse:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="system_admin")
    revoked = await ctx.sessions.revoke_scim_token(token_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail="SCIM token not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="scim_token.revoke",
        resource_type="scim_token",
        resource_id=token_id,
        details={"name": revoked.name},
    )
    return revoked


# ---------- User Management (Admin RBAC) ----------


# The users and API-key lists are bounded and keyset-paged. The body keeps its list
# shape; the next page's opaque cursor comes back in X-Next-Cursor, passed back as ?cursor=.
_NEXT_CURSOR_HEADER = "X-Next-Cursor"
_LIST_MAX = 1000


def _page_cursor(cursor: str | None) -> Any:
    if not cursor:
        return None
    try:
        return decode_cursor(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/v1/admin/users", response_model=list[UserResponse])
async def list_users(
    request: Request,
    response: Response,
    limit: int = Query(default=_LIST_MAX, ge=1, le=_LIST_MAX),
    cursor: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> list[UserResponse]:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    after = _page_cursor(cursor)
    if principal.is_system_admin:
        users = await ctx.sessions.list_users(limit=limit, after=after)
    else:
        # The can_manage_scoped_resource rules, evaluated in SQL so paging stays exact.
        wildcard = "*" in principal.allowed_namespaces
        users = await ctx.sessions.list_users(
            max_role=principal.role,
            within_namespaces=None if wildcard else principal.allowed_namespaces,
            exclude_wildcard=True,
            limit=limit,
            after=after,
        )
    # The cursor follows the last row scanned, before the defensive re-check below.
    if len(users) >= limit:
        response.headers[_NEXT_CURSOR_HEADER] = encode_cursor(users[-1].createdAt, users[-1].id)
    if principal.is_system_admin:
        return users
    return [u for u in users if can_manage_scoped_resource(principal, u.role, u.allowedNamespaces)]


@router.post("/v1/admin/users", response_model=UserResponse)
async def create_user(
    req: UserCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> UserResponse:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    enforce_role_ceiling(principal, req.role)
    allowed_ns = resolve_and_validate_namespaces(
        principal,
        req.allowedNamespaces,
        target_role=req.role,
        default_namespace=ctx.settings.agents_namespace,
    )
    existing = await ctx.sessions.get_user_by_email(req.email)
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"User '{req.email}' already exists")
    created = await ctx.sessions.create_user(
        email=req.email,
        name=req.name,
        role=req.role,
        password=req.password,
        auth_provider="local",
        allowed_namespaces=allowed_ns,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="user.create",
        resource_type="user",
        resource_id=created.email,
        details={"role": created.role, "allowedNamespaces": created.allowedNamespaces},
    )
    return created


@router.patch("/v1/admin/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: str,
    req: UserUpdateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> UserResponse:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    target = await ctx.sessions.get_user_by_id(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not can_manage_scoped_resource(principal, target.role, target.parsed_namespaces()):
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions to modify this user account",
        )
    if req.password is not None and not _is_local_account(target.auth_provider):
        raise HTTPException(
            status_code=400,
            detail="Passwords can only be set on local accounts; this user signs in through SSO",
        )
    if req.role is not None:
        enforce_role_ceiling(principal, req.role)
    validated_ns: list[str] | None = None
    if req.allowedNamespaces is not None:
        validated_ns = resolve_and_validate_namespaces(
            principal,
            req.allowedNamespaces,
            target_role=req.role or target.role,
            default_namespace=ctx.settings.agents_namespace,
        )
    elif (
        req.role is not None
        and req.role != target.role
        and req.role != "system_admin"
        and "*" in target.parsed_namespaces()
    ):
        # A role change must not silently keep cluster-wide scope: a demoted system_admin
        # would otherwise stay admin of every tenant, and keep its API keys alive. Granting
        # '*' to a lower role has to be explicit (allowedNamespaces=["*"], system_admin only).
        validated_ns = [ctx.settings.agents_namespace]
    updated = await ctx.sessions.update_user(
        user_id=user_id,
        name=req.name,
        role=req.role,
        is_active=req.isActive,
        password=req.password,
        allowed_namespaces=validated_ns,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target.is_active and not updated.isActive:
        await revoke_user_sessions(ctx, updated.id)
    await record_audit(
        ctx,
        request,
        principal,
        action="user.update",
        resource_type="user",
        resource_id=updated.email,
        details={"role": updated.role, "isActive": updated.isActive},
    )
    return updated


@router.delete("/v1/admin/users/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    if principal.subject == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own active admin account")
    target = await ctx.sessions.get_user_by_id(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not can_manage_scoped_resource(principal, target.role, target.parsed_namespaces()):
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions to delete this user account",
        )
    deleted = await ctx.sessions.delete_user(user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="user.delete",
        resource_type="user",
        resource_id=target.email,
    )
    return {"deleted": True}


# ---------- API Keys CRUD ----------


@router.get("/v1/api-keys", response_model=list[ApiKeyResponse])
async def list_api_keys(
    request: Request,
    response: Response,
    limit: int = Query(default=_LIST_MAX, ge=1, le=_LIST_MAX),
    cursor: str | None = Query(default=None),
    include_revoked: bool = Query(default=True, alias="includeRevoked"),
    authorization: str | None = Header(default=None),
) -> list[ApiKeyResponse]:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    before = _page_cursor(cursor)
    if principal.is_system_admin:
        keys = await ctx.sessions.list_api_keys(include_revoked, limit=limit, before=before)
    else:
        wildcard = "*" in principal.allowed_namespaces
        keys = await ctx.sessions.list_api_keys(
            include_revoked,
            exclude_roles=("system_admin",),
            within_namespaces=None if wildcard else principal.allowed_namespaces,
            exclude_empty=not (wildcard and principal.role == "admin"),
            limit=limit,
            before=before,
        )
    if len(keys) >= limit:
        response.headers[_NEXT_CURSOR_HEADER] = encode_cursor(keys[-1].createdAt, keys[-1].id)
    return keys


@router.post("/v1/api-keys", response_model=ApiKeyCreatedResponse)
async def create_api_key(
    req: ApiKeyCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ApiKeyCreatedResponse:
    ctx = get_ctx(request)
    if req.role == "system_admin":
        required_role = "system_admin"
    elif req.keyType == "private" or req.role == "admin":
        required_role = "admin"
    else:
        required_role = "operator"
    principal = await authenticate_private(ctx, request, authorization, min_role=required_role)
    enforce_role_ceiling(principal, req.role)
    allowed_ns = resolve_and_validate_namespaces(
        principal,
        req.allowedNamespaces,
        target_role=req.role,
        default_namespace=ctx.settings.agents_namespace,
    )
    try:
        created = await ctx.sessions.create_api_key(
            name=req.name,
            key_type=req.keyType,
            role=req.role,
            created_by=principal.email,
            expires_in_days=req.expiresInDays,
            allowed_namespaces=allowed_ns,
            owner_user_id=await api_key_owner_for(ctx, principal),
        )
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    await record_audit(
        ctx,
        request,
        principal,
        action="api_key.create",
        resource_type="api_key",
        resource_id=created.id,
        details={
            "name": created.name,
            "keyType": created.keyType,
            "role": created.role,
            "allowedNamespaces": created.allowedNamespaces,
        },
    )
    return created


@router.delete("/v1/api-keys/{key_id}", response_model=ApiKeyResponse)
async def revoke_api_key(
    key_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ApiKeyResponse:
    ctx = get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
    target_key = await ctx.sessions.get_api_key(key_id)
    if target_key is None:
        raise HTTPException(status_code=404, detail="API key not found")
    # Same bar as creating one: operators manage pk_ keys, admins manage sk_ keys.
    if target_key.keyType == "private" and ROLE_LEVEL.get(principal.role, 0) < ROLE_LEVEL["admin"]:
        raise HTTPException(
            status_code=403,
            detail="Revoking a private (sk_) API key requires the 'admin' role",
        )
    if not can_manage_scoped_resource(principal, target_key.role, target_key.allowedNamespaces):
        raise HTTPException(
            status_code=403,
            detail="Insufficient permissions to revoke this API key",
        )
    revoked = await ctx.sessions.revoke_api_key(key_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail="API key not found")
    await record_audit(
        ctx,
        request,
        principal,
        action="api_key.revoke",
        resource_type="api_key",
        resource_id=key_id,
        details={"name": revoked.name},
    )
    return revoked
