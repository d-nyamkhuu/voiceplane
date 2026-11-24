"""Unified Authentication (OAuth2/OIDC + Local Login + DB/Env API Keys) and RBAC enforcement."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import HTTPException, Request
from pipecat_k8s_common.auth import constant_time_compare, verify_bearer_token
from pipecat_k8s_common.constants import RESERVED_SYSTEM_NAMESPACES

from pipecat_k8s_gateway.context import GatewayContext

SESSION_COOKIE_NAME = "pipecat_session"
OAUTH_STATE_COOKIE_NAME = "pipecat_oauth_state"
ROLE_LEVEL = {"viewer": 1, "operator": 2, "admin": 3, "system_admin": 4}


@dataclass
class Principal:
    """Authenticated caller identity (user session, DB API key, static env key, or dev fallback)."""

    subject: str
    email: str
    name: str
    role: str  # viewer | operator | admin | system_admin
    auth_type: str  # user_jwt | api_key | env_key | dev_open
    allowed_namespaces: list[str] = field(default_factory=lambda: ["*"])

    @property
    def is_system_admin(self) -> bool:
        return self.role == "system_admin"


def is_reserved_system_namespace(namespace: str) -> bool:
    """Return True if ``namespace`` is a Kubernetes or Pipecat control-plane namespace."""
    pod_ns = os.getenv("POD_NAMESPACE", "pipecat-system")
    return namespace in RESERVED_SYSTEM_NAMESPACES or namespace == pod_ns


def enforce_workload_namespace(namespace: str) -> None:
    """Prevent deploying agent pods or mutating tenant secrets in control-plane namespaces."""
    if is_reserved_system_namespace(namespace):
        raise HTTPException(
            status_code=403,
            detail=f"Namespace '{namespace}' is reserved for cluster control-plane workloads",
        )


def enforce_concrete_namespace(namespace: str, action: str = "perform this action") -> None:
    """Reject cluster-wide '*' wildcard for organization-scoped operations."""
    if namespace == "*":
        raise HTTPException(
            status_code=400,
            detail=f"Select a specific organization/namespace to {action}",
        )


def resolve_target_namespace(
    principal: Principal,
    requested_namespace: str | None,
    default_namespace: str,
    *,
    action: str = "perform this action",
) -> str:
    """Resolve target namespace for a caller, honoring single-org scoped API keys & users.

    - Explicit ``requested_namespace`` is always used (checked by ``enforce_namespace_access``).
    - If omitted and the caller is scoped to a single concrete org (e.g. a Pipecat Cloud-style
      org-scoped ``pk_...`` key), automatically targets that org instead of failing with 403 on
      the cluster's default namespace.
    - If omitted and the caller spans multiple specific orgs without ``default_namespace``,
      requires an explicit namespace rather than guessing.
    """
    if requested_namespace:
        return requested_namespace
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return default_namespace
    if default_namespace in principal.allowed_namespaces:
        return default_namespace
    if len(principal.allowed_namespaces) == 1:
        return principal.allowed_namespaces[0]
    raise HTTPException(
        status_code=400,
        detail=f"Specify an organization/namespace to {action}",
    )


def enforce_namespace_access(principal: Principal, namespace: str) -> None:
    """Enforce multi-tenant organization/namespace scoping (``*`` requires ``system_admin``)."""
    if namespace == "*":
        if principal.is_system_admin:
            return
        raise HTTPException(
            status_code=403,
            detail="Cluster-wide view ('*') requires the 'system_admin' role",
        )
    if principal.is_system_admin or "*" in principal.allowed_namespaces:
        return
    if namespace not in principal.allowed_namespaces:
        raise HTTPException(
            status_code=403,
            detail=f"Access denied for organization/namespace '{namespace}'",
        )


def enforce_role_ceiling(principal: Principal, target_role: str) -> None:
    """Prevent vertical privilege escalation: callers cannot assign roles above their own."""
    caller_lvl = ROLE_LEVEL.get(principal.role, 0)
    target_lvl = ROLE_LEVEL.get(target_role, 99)
    if target_role == "system_admin" and not principal.is_system_admin:
        raise HTTPException(
            status_code=403,
            detail="Only 'system_admin' may assign or manage the 'system_admin' role",
        )
    if target_lvl > caller_lvl:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Cannot assign role '{target_role}' exceeding your own role '{principal.role}'"
            ),
        )


def resolve_and_validate_namespaces(
    principal: Principal,
    requested: list[str] | None,
    *,
    target_role: str,
    default_namespace: str,
) -> list[str]:
    """Validate requested allowedNamespaces against caller's scope (no horizontal escalation)."""
    if requested is None:
        if target_role == "system_admin" and principal.is_system_admin:
            return ["*"]
        if principal.is_system_admin or "*" in principal.allowed_namespaces:
            return [default_namespace]
        return list(principal.allowed_namespaces)

    cleaned = list(dict.fromkeys(ns.strip() for ns in requested if ns and ns.strip()))
    if not cleaned:
        raise HTTPException(
            status_code=400, detail="allowedNamespaces must contain at least one namespace"
        )
    for ns in cleaned:
        if ns == "*":
            if not principal.is_system_admin:
                raise HTTPException(
                    status_code=403,
                    detail="Only 'system_admin' may grant cluster-wide ('*') namespace access",
                )
        else:
            enforce_workload_namespace(ns)
            enforce_namespace_access(principal, ns)
    return cleaned


def can_manage_scoped_resource(
    principal: Principal, resource_role: str, resource_namespaces: list[str]
) -> bool:
    """Return True if caller has both sufficient role level and namespace scope over resource."""
    if principal.is_system_admin:
        return True
    if ROLE_LEVEL.get(resource_role, 99) > ROLE_LEVEL.get(principal.role, 0):
        return False
    if "*" in resource_namespaces:
        return False
    if "*" in principal.allowed_namespaces:
        return True
    return all(ns in principal.allowed_namespaces for ns in resource_namespaces)


def map_oidc_groups(
    groups: list[str],
    group_role_map: dict[str, str],
    group_ns_map: dict[str, list[str]],
) -> tuple[str | None, list[str] | None]:
    """Map IdP OIDC groups to the highest matching RBAC role and union of allowed namespaces."""
    best_role: str | None = None
    best_level = 0
    namespaces: set[str] = set()
    for g in groups:
        mapped_role = group_role_map.get(g)
        if mapped_role and ROLE_LEVEL.get(mapped_role, 0) > best_level:
            best_role = mapped_role
            best_level = ROLE_LEVEL[mapped_role]
        for ns in group_ns_map.get(g, []):
            namespaces.add(ns)
    if best_role == "system_admin":
        return best_role, ["*"]
    return best_role, sorted(namespaces) if namespaces else None


def mint_user_jwt(secret: str, user_id: str, email: str, name: str, role: str, ttl: int) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": user_id,
            "email": email,
            "name": name,
            "role": role,
            "iat": now,
            "exp": now + ttl,
            "typ": "dashboard",
        },
        secret,
        algorithm="HS256",
    )


def verify_user_jwt(secret: str, token: str) -> dict[str, Any] | None:
    try:
        payload = jwt.decode(token, secret, algorithms=["HS256"])
        if payload.get("typ") != "dashboard":
            return None
        return payload
    except Exception:
        return None


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


async def authenticate_public(
    ctx: GatewayContext,
    request: Request,
    authorization: str | None,
) -> Principal:
    """Authenticate a client calling /v1/public/* endpoints.

    Accepts:
    - Static env public/private keys (PIPECAT_PUBLIC_API_KEYS / PIPECAT_PRIVATE_API_KEYS)
    - DB-managed `pk_...` or `sk_...` API keys
    - Logged-in Dashboard user session cookie / JWT (for Voice Playground!)
    - Open access only when auth_mode == 'optional' AND no static public keys are configured
      AND no invalid Bearer token was supplied.
    """
    token = _extract_bearer(authorization)
    cookie_jwt = request.cookies.get(SESSION_COOKIE_NAME)

    # 1. Explicit Bearer token supplied -> must be valid
    if token:
        env_keys = ctx.settings.parsed_public_keys() + ctx.settings.parsed_private_keys()
        if env_keys and verify_bearer_token(f"Bearer {token}", env_keys):
            return Principal("env-public", "env@local", "Env Key", "operator", "env_key")

        db_key = await ctx.sessions.verify_api_key(token, allowed_types=("public", "private"))
        if db_key is not None:
            return Principal(
                db_key.id,
                db_key.createdBy or "api-key",
                db_key.name,
                db_key.role,
                "api_key",
                db_key.allowedNamespaces,
            )

        claims = verify_user_jwt(ctx.settings.jwt_secret, token)
        if claims is not None:
            user = await ctx.sessions.get_user_by_id(str(claims["sub"]))
            if user is None or not user.is_active:
                raise HTTPException(status_code=401, detail="User account is inactive")
            return Principal(
                user.id,
                user.email,
                user.name,
                user.role,
                "user_jwt",
                user.parsed_namespaces(),
            )

        # In optional mode with no static keys and no DB keys, allow arbitrary dev token
        # (e.g. official pipecatcloud Session(api_key="pk_dev_test") on local kind)
        if (
            ctx.settings.auth_mode != "enforced"
            and not env_keys
            and not await ctx.sessions.has_active_keys("public")
        ):
            return Principal("dev-open", "dev@pipecat.local", "Dev Caller", "operator", "dev_open")

        raise HTTPException(status_code=401, detail="Invalid or revoked public API key")

    # 2. Dashboard cookie JWT (e.g. browser Voice Playground)
    if cookie_jwt:
        claims = verify_user_jwt(ctx.settings.jwt_secret, cookie_jwt)
        if claims is None:
            raise HTTPException(status_code=401, detail="Session expired or invalid")
        user = await ctx.sessions.get_user_by_id(str(claims["sub"]))
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="User account is inactive")
        return Principal(
            user.id,
            user.email,
            user.name,
            user.role,
            "user_jwt",
            user.parsed_namespaces(),
        )

    # 3. No credentials provided
    env_public = ctx.settings.parsed_public_keys()
    if ctx.settings.auth_mode == "enforced" or env_public:
        raise HTTPException(status_code=401, detail="Missing public API key")

    return Principal("dev-open", "dev@pipecat.local", "Dev Caller", "operator", "dev_open")


async def authenticate_private(
    ctx: GatewayContext,
    request: Request,
    authorization: str | None,
    min_role: str = "viewer",
) -> Principal:
    """Authenticate and RBAC-authorize a management/dashboard call (/v1/*)."""
    token = _extract_bearer(authorization)
    cookie_jwt = request.cookies.get(SESSION_COOKIE_NAME)
    principal: Principal | None = None

    if token:
        env_private = ctx.settings.parsed_private_keys()
        if env_private and verify_bearer_token(f"Bearer {token}", env_private):
            principal = Principal(
                "env-admin", "env@local", "Env Private Key", "system_admin", "env_key"
            )
        else:
            db_key = await ctx.sessions.verify_api_key(token, allowed_types=("private",))
            if db_key is not None:
                principal = Principal(
                    db_key.id,
                    db_key.createdBy or "api-key",
                    db_key.name,
                    db_key.role,
                    "api_key",
                    db_key.allowedNamespaces,
                )
            else:
                claims = verify_user_jwt(ctx.settings.jwt_secret, token)
                if claims is not None:
                    user = await ctx.sessions.get_user_by_id(str(claims["sub"]))
                    if user is None or not user.is_active:
                        raise HTTPException(status_code=401, detail="User account is inactive")
                    principal = Principal(
                        user.id,
                        user.email,
                        user.name,
                        user.role,
                        "user_jwt",
                        user.parsed_namespaces(),
                    )
                elif (
                    ctx.settings.auth_mode != "enforced"
                    and not env_private
                    and not await ctx.sessions.has_active_keys("private")
                ):
                    principal = Principal(
                        "dev-admin", "admin@pipecat.local", "Dev Admin", "system_admin", "dev_open"
                    )
                else:
                    raise HTTPException(
                        status_code=401, detail="Invalid or missing private API key"
                    )
    elif cookie_jwt:
        claims = verify_user_jwt(ctx.settings.jwt_secret, cookie_jwt)
        if claims is None:
            raise HTTPException(status_code=401, detail="Session expired; please sign in")
        user = await ctx.sessions.get_user_by_id(str(claims["sub"]))
        if user is None or not user.is_active:
            raise HTTPException(status_code=401, detail="User account is inactive")
        principal = Principal(
            user.id,
            user.email,
            user.name,
            user.role,
            "user_jwt",
            user.parsed_namespaces(),
        )

    if principal is None:
        env_private = ctx.settings.parsed_private_keys()
        if (
            ctx.settings.auth_mode == "enforced"
            or env_private
            or await ctx.sessions.has_active_keys("private")
        ):
            raise HTTPException(status_code=401, detail="Authentication required")
        principal = Principal(
            "dev-admin", "admin@pipecat.local", "Dev Admin", "system_admin", "dev_open"
        )

    if ROLE_LEVEL.get(principal.role, 0) < ROLE_LEVEL.get(min_role, 1):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Insufficient permissions: requires '{min_role}' role "
                f"(current: '{principal.role}')"
            ),
        )
    return principal


# ---------- OAuth2 / OIDC PKCE Helpers ----------


def _oauth_state_key(state: str) -> str:
    return f"pipecat:oauth_state:{state}"


async def resolve_oauth2_endpoints(ctx: GatewayContext) -> tuple[str, str, str]:
    """Resolve (authorize_url, token_url, userinfo_url) via explicit config or OIDC discovery."""
    cfg = ctx.settings
    auth_url = cfg.oauth2_authorize_url
    token_url = cfg.oauth2_token_url
    userinfo_url = cfg.oauth2_userinfo_url

    if cfg.oauth2_issuer_url and not (auth_url and token_url and userinfo_url):
        discovery_url = (
            f"{cfg.oauth2_issuer_url.rstrip('/')}/.well-known/openid-configuration"
        )
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(discovery_url)
            resp.raise_for_status()
            doc = resp.json()
        auth_url = auth_url or doc["authorization_endpoint"]
        token_url = token_url or doc["token_endpoint"]
        userinfo_url = userinfo_url or doc.get("userinfo_endpoint", "")

    if not (auth_url and token_url and userinfo_url):
        raise HTTPException(
            status_code=500,
            detail="OAuth2 endpoints not configured (set issuer URL or explicit URLs)",
        )
    return auth_url, token_url, userinfo_url


async def build_oauth2_authorize_redirect(ctx: GatewayContext) -> tuple[str, str]:
    """Create PKCE verifier + CSRF state stored in Redis and return (authorize_url, state)."""
    auth_url, _, _ = await resolve_oauth2_endpoints(ctx)
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    await ctx.redis.set(
        _oauth_state_key(state),
        json.dumps({"verifier": verifier}),
        ex=600,
    )
    params = {
        "client_id": ctx.settings.oauth2_client_id,
        "redirect_uri": ctx.settings.resolved_oauth2_redirect_uri(),
        "response_type": "code",
        "scope": ctx.settings.oauth2_scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    sep = "&" if "?" in auth_url else "?"
    return f"{auth_url}{sep}{urlencode(params)}", state


async def exchange_oauth2_callback(
    ctx: GatewayContext,
    code: str,
    state: str,
    state_cookie: str | None = None,
) -> tuple[str, str, str, list[str]]:
    """Validate browser-bound CSRF state, exchange code+PKCE for token, and verify email."""
    if not state_cookie or not constant_time_compare(state, state_cookie):
        raise HTTPException(status_code=400, detail="OAuth2 state mismatch (CSRF check failed)")

    state_key = _oauth_state_key(state)
    raw_state = await ctx.redis.getdel(state_key)
    if not raw_state:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth2 state")
    verifier = json.loads(raw_state)["verifier"]

    _, token_url, userinfo_url = await resolve_oauth2_endpoints(ctx)
    async with httpx.AsyncClient(timeout=15.0) as client:
        tok_resp = await client.post(
            token_url,
            headers={"Accept": "application/json"},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": ctx.settings.resolved_oauth2_redirect_uri(),
                "client_id": ctx.settings.oauth2_client_id,
                "client_secret": ctx.settings.oauth2_client_secret,
                "code_verifier": verifier,
            },
        )
        if tok_resp.status_code >= 400:
            raise HTTPException(status_code=401, detail="OAuth2 token exchange failed")
        tok_data = tok_resp.json()
        access_token = tok_data.get("access_token")
        if not access_token:
            raise HTTPException(
                status_code=401, detail="OAuth2 provider did not return access_token"
            )

        ui_resp = await client.get(
            userinfo_url,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        if ui_resp.status_code >= 400:
            raise HTTPException(status_code=401, detail="Failed to fetch OAuth2 user profile")
        profile: dict[str, Any] = ui_resp.json()

        email: str | None = None
        if "api.github.com" in userinfo_url:
            # Always verify email via GitHub's /user/emails endpoint (primary + verified)
            em_resp = await client.get(
                "https://api.github.com/user/emails",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            )
            if em_resp.status_code == 200:
                for entry in em_resp.json():
                    if entry.get("primary") and entry.get("verified"):
                        email = entry.get("email")
                        break
        else:
            if profile.get("email_verified") is not True:
                raise HTTPException(
                    status_code=403,
                    detail="OAuth2/OIDC provider did not assert a verified email address",
                )
            email = profile.get("email")

    if not email:
        raise HTTPException(
            status_code=400, detail="OAuth2 profile did not provide a verified email address"
        )

    allowed_domains = ctx.settings.parsed_oauth2_allowed_domains()
    if allowed_domains:
        domain = str(email).split("@")[-1].lower()
        if domain not in allowed_domains:
            raise HTTPException(
                status_code=403,
                detail=f"Email domain '{domain}' is not permitted for this cluster",
            )

    subject = str(profile.get("sub") or profile.get("id") or email)
    name = str(profile.get("name") or profile.get("login") or email.split("@", 1)[0])
    raw_groups = profile.get(ctx.settings.oauth2_groups_claim) or []
    groups = [str(g) for g in raw_groups] if isinstance(raw_groups, list) else []
    return str(email).lower(), name, subject, groups
