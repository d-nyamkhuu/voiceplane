"""OAuth2/OIDC + Local Auth, User Management (RBAC), and API Key CRUD routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pipecat_k8s_common.auth import verify_password
from pipecat_k8s_common.models import (
    ApiKeyCreatedResponse,
    ApiKeyCreateRequest,
    ApiKeyResponse,
    AuthConfigResponse,
    ChangePasswordRequest,
    LocalLoginRequest,
    UserCreateRequest,
    UserResponse,
    UserUpdateRequest,
)

from pipecat_k8s_gateway.auth_service import (
    SESSION_COOKIE_NAME,
    Principal,
    authenticate_private,
    build_oauth2_authorize_redirect,
    exchange_oauth2_callback,
    map_oidc_groups,
    mint_user_jwt,
)
from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.rate_limit import client_ip, enforce_rate_limit
from pipecat_k8s_gateway.routes.audit import record_audit

router = APIRouter(tags=["auth"])


def _get_ctx(request: Request) -> GatewayContext:
    return request.app.state.ctx


def _set_session_cookie(response: Response, ctx: GatewayContext, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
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
    ctx = _get_ctx(request)
    cfg = ctx.settings
    return AuthConfigResponse(
        authMode=cfg.auth_mode,
        authRequired=cfg.auth_mode == "enforced",
        localLoginEnabled=cfg.local_auth_enabled,
        oauth2Enabled=cfg.oauth2_enabled,
        oauth2ProviderName=cfg.oauth2_provider_name if cfg.oauth2_enabled else None,
        oauth2LoginUrl="/auth/oauth2/login" if cfg.oauth2_enabled else None,
    )


@router.post("/auth/login")
async def local_login(req: LocalLoginRequest, request: Request) -> JSONResponse:
    ctx = _get_ctx(request)
    if not ctx.settings.local_auth_enabled:
        raise HTTPException(status_code=403, detail="Local password login is disabled")

    await enforce_rate_limit(
        ctx.redis,
        bucket="login",
        identifier=client_ip(request),
        limit_per_minute=ctx.settings.rate_limit_login_rpm,
    )

    user = await ctx.sessions.get_user_by_email(req.email)
    if user is None or not verify_password(req.password, user.password_hash):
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
    principal = Principal(user.id, user.email, user.name, user.role, "local")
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
    )
    resp = JSONResponse({"accessToken": token, "user": user.to_response().model_dump(mode="json")})
    _set_session_cookie(resp, ctx, token)
    return resp


@router.post("/auth/logout")
async def logout() -> JSONResponse:
    resp = JSONResponse({"loggedOut": True})
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/auth/me")
async def auth_me(
    request: Request, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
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
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="viewer")
    user = await ctx.sessions.get_user_by_id(principal.subject)
    if user is None or user.auth_provider != "local":
        raise HTTPException(
            status_code=400,
            detail="Password rotation is only available for local accounts",
        )
    if not verify_password(req.currentPassword, user.password_hash):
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
    ctx = _get_ctx(request)
    if not ctx.settings.oauth2_enabled:
        raise HTTPException(status_code=400, detail="OAuth2 authentication is not enabled")
    redirect_url = await build_oauth2_authorize_redirect(ctx)
    return RedirectResponse(url=redirect_url, status_code=302)


@router.get("/auth/oauth2/callback")
async def oauth2_callback(code: str, state: str, request: Request) -> RedirectResponse:
    ctx = _get_ctx(request)
    if not ctx.settings.oauth2_enabled:
        raise HTTPException(status_code=400, detail="OAuth2 authentication is not enabled")

    email, name, subject, groups = await exchange_oauth2_callback(ctx, code=code, state=state)
    synced_role, synced_ns = map_oidc_groups(
        groups=groups,
        group_role_map=ctx.settings.parsed_group_role_map(),
        group_ns_map=ctx.settings.parsed_group_namespace_map(),
    )
    user = await ctx.sessions.upsert_oauth_user(
        email=email,
        name=name,
        subject=subject,
        default_role=ctx.settings.oauth2_default_role,
        synced_role=synced_role,
        allowed_namespaces=synced_ns,
    )
    if not user.isActive:
        raise HTTPException(status_code=403, detail="User account is disabled")

    token = mint_user_jwt(
        secret=ctx.settings.jwt_secret,
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        ttl=ctx.settings.jwt_ttl_seconds,
    )
    resp = RedirectResponse(url="/", status_code=302)
    _set_session_cookie(resp, ctx, token)
    return resp


# ---------- User Management (Admin RBAC) ----------


@router.get("/v1/admin/users", response_model=list[UserResponse])
async def list_users(
    request: Request, authorization: str | None = Header(default=None)
) -> list[UserResponse]:
    ctx = _get_ctx(request)
    await authenticate_private(ctx, request, authorization, min_role="admin")
    return await ctx.sessions.list_users()


@router.post("/v1/admin/users", response_model=UserResponse)
async def create_user(
    req: UserCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> UserResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    existing = await ctx.sessions.get_user_by_email(req.email)
    if existing is not None:
        raise HTTPException(status_code=409, detail=f"User '{req.email}' already exists")
    created = await ctx.sessions.create_user(
        email=req.email,
        name=req.name,
        role=req.role,
        password=req.password,
        auth_provider="local",
        allowed_namespaces=req.allowedNamespaces,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="user.create",
        resource_type="user",
        resource_id=created.email,
        details={"role": created.role},
    )
    return created


@router.patch("/v1/admin/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: str,
    req: UserUpdateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> UserResponse:
    ctx = _get_ctx(request)
    await authenticate_private(ctx, request, authorization, min_role="admin")
    updated = await ctx.sessions.update_user(
        user_id=user_id,
        name=req.name,
        role=req.role,
        is_active=req.isActive,
        password=req.password,
        allowed_namespaces=req.allowedNamespaces,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    return updated


@router.delete("/v1/admin/users/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, bool]:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="admin")
    if principal.subject == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own active admin account")
    deleted = await ctx.sessions.delete_user(user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    return {"deleted": True}


# ---------- API Keys CRUD ----------


@router.get("/v1/api-keys", response_model=list[ApiKeyResponse])
async def list_api_keys(
    request: Request, authorization: str | None = Header(default=None)
) -> list[ApiKeyResponse]:
    ctx = _get_ctx(request)
    await authenticate_private(ctx, request, authorization, min_role="viewer")
    return await ctx.sessions.list_api_keys()


@router.post("/v1/api-keys", response_model=ApiKeyCreatedResponse)
async def create_api_key(
    req: ApiKeyCreateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ApiKeyCreatedResponse:
    ctx = _get_ctx(request)
    required_role = "admin" if (req.keyType == "private" or req.role == "admin") else "operator"
    principal = await authenticate_private(ctx, request, authorization, min_role=required_role)
    created = await ctx.sessions.create_api_key(
        name=req.name,
        key_type=req.keyType,
        role=req.role,
        created_by=principal.email,
        expires_in_days=req.expiresInDays,
        allowed_namespaces=req.allowedNamespaces,
    )
    await record_audit(
        ctx,
        request,
        principal,
        action="api_key.create",
        resource_type="api_key",
        resource_id=created.id,
        details={"name": created.name, "keyType": created.keyType, "role": created.role},
    )
    return created


@router.delete("/v1/api-keys/{key_id}", response_model=ApiKeyResponse)
async def revoke_api_key(
    key_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> ApiKeyResponse:
    ctx = _get_ctx(request)
    principal = await authenticate_private(ctx, request, authorization, min_role="operator")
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
