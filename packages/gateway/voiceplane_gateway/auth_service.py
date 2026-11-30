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
from voiceplane_common.auth import constant_time_compare, verify_bearer_token
from voiceplane_common.constants import RESERVED_SYSTEM_NAMESPACES, ROLE_LEVEL

from voiceplane_gateway.context import GatewayContext

SESSION_COOKIE_NAME = "voiceplane_session"
# With Secure cookies the __Host- prefix pins the cookie to this exact origin and path "/".
SECURE_SESSION_COOKIE_NAME = "__Host-voiceplane_session"
OAUTH_STATE_COOKIE_NAME = "voiceplane_oauth_state"


def session_cookie_name(ctx: GatewayContext) -> str:
    return SECURE_SESSION_COOKIE_NAME if ctx.settings.cookie_secure else SESSION_COOKIE_NAME


def _session_cookie(ctx: GatewayContext, request: Request) -> str | None:
    return request.cookies.get(session_cookie_name(ctx))


def _dev_mode(ctx: GatewayContext) -> bool:
    """Anonymous development access only for the exact, explicit value ``optional``."""
    return ctx.settings.auth_mode == "optional"


@dataclass
class Principal:
    """Authenticated caller identity (user session, DB API key, static env key, or dev fallback)."""

    subject: str
    email: str
    name: str
    role: str  # viewer | operator | admin | system_admin
    auth_type: str  # user_jwt | api_key | env_key | dev_open
    # Fail closed: a principal is scoped to nothing unless namespaces are granted explicitly.
    allowed_namespaces: list[str] = field(default_factory=list)
    # "public" (pk_ / static public key: may ship inside client apps) or "private" (sk_ / static
    # private key) for key credentials; None for user sessions and the dev fallback.
    key_type: str | None = None

    @property
    def is_system_admin(self) -> bool:
        return self.role == "system_admin"


def is_reserved_system_namespace(namespace: str) -> bool:
    """Return True if ``namespace`` is a Kubernetes or Voiceplane control-plane namespace."""
    pod_ns = os.getenv("POD_NAMESPACE", "voiceplane-system")
    return namespace in RESERVED_SYSTEM_NAMESPACES or namespace == pod_ns


def enforce_workload_namespace(namespace: str) -> None:
    """Prevent deploying agent pods or mutating tenant secrets in control-plane namespaces."""
    if is_reserved_system_namespace(namespace):
        raise HTTPException(
            status_code=403,
            detail=f"Namespace '{namespace}' is reserved for cluster control-plane workloads",
        )


async def enforce_registered_namespace(ctx: GatewayContext, namespace: str) -> None:
    """Tenant operations only target the default agents namespace or a live project.

    A namespace whose project was deleted (or that was never registered) is refused even if a
    stale credential still lists it.
    """
    if namespace in ("*", ctx.settings.agents_namespace):
        return
    if await ctx.sessions.is_registered_namespace(namespace):
        return
    # 403 (not 404) so the response doesn't reveal which namespaces exist.
    raise HTTPException(
        status_code=403,
        detail=f"Access denied for organization/namespace '{namespace}'",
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


def enforce_min_role(principal: Principal, min_role: str) -> None:
    """403 unless ``principal`` holds ``min_role`` or higher (same rule as ``require_role``)."""
    if ROLE_LEVEL.get(principal.role, 0) < ROLE_LEVEL.get(min_role, 1):
        raise HTTPException(
            status_code=403,
            detail=(
                f"Insufficient permissions: requires '{min_role}' role "
                f"(current: '{principal.role}')"
            ),
        )


def enforce_private_credential(principal: Principal, action: str) -> None:
    """403 for public keys: they ship inside client apps, so they must not reach the PSTN."""
    if principal.key_type == "public":
        raise HTTPException(
            status_code=403,
            detail=(
                f"A public API key cannot {action}: use a private (sk_) key or a signed-in operator"
            ),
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
    if not resource_namespaces:
        return "*" in principal.allowed_namespaces and principal.role == "admin"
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


def credential_fingerprint(password_hash: str | None) -> str:
    """Short fingerprint of the user's credential: changing the password revokes old JWTs."""
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def _revoked_jwt_key(jti: str) -> str:
    return f"voiceplane:jwt-revoked:{jti}"


def _sessions_revoked_key(user_id: str) -> str:
    return f"voiceplane:user-sessions-revoked:{user_id}"


def mint_user_jwt(
    secret: str,
    user_id: str,
    email: str,
    name: str,
    role: str,
    ttl: int,
    password_hash: str | None = None,
) -> str:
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
            "jti": secrets.token_hex(16),
            "cfp": credential_fingerprint(password_hash),
        },
        secret,
        algorithm="HS256",
    )


async def revoke_user_jwt(ctx: GatewayContext, token: str | None) -> None:
    """Server-side logout: deny-list the token's jti until it would have expired."""
    if not token:
        return
    claims = verify_user_jwt(ctx.settings.jwt_secret, token)
    if not claims or not claims.get("jti"):
        return
    ttl = max(1, int(claims.get("exp", 0)) - int(time.time()))
    await ctx.redis.set(_revoked_jwt_key(str(claims["jti"])), "1", ex=ttl)


async def revoke_user_sessions(ctx: GatewayContext, user_id: str) -> None:
    """End every dashboard session the user holds right now (account disabled / deprovisioned).

    The per-request ``is_active`` check only *suspends* a disabled user's sessions; without this
    cut-off, re-enabling the account would bring every old cookie back to life (including a
    stolen one). Tokens issued at or before this second stay dead until they would have expired.
    """
    await ctx.redis.set(
        _sessions_revoked_key(user_id),
        str(int(time.time())),
        ex=max(1, int(ctx.settings.jwt_ttl_seconds)),
    )


async def _principal_from_user_jwt(
    ctx: GatewayContext, token: str, *, expired_detail: str
) -> Principal | None:
    """Resolve a dashboard JWT to a Principal, re-checking the user row and revocation."""
    claims = verify_user_jwt(ctx.settings.jwt_secret, token)
    if claims is None:
        return None
    jti = claims.get("jti")
    if not jti or await ctx.redis.get(_revoked_jwt_key(str(jti))):
        raise HTTPException(status_code=401, detail=expired_detail)
    cutoff = await ctx.redis.get(_sessions_revoked_key(str(claims["sub"])))
    if cutoff is not None and int(claims.get("iat", 0)) <= int(cutoff):
        raise HTTPException(status_code=401, detail=expired_detail)
    user = await ctx.sessions.get_user_by_id(str(claims["sub"]))
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="User account is inactive")
    if not constant_time_compare(
        str(claims.get("cfp", "")), credential_fingerprint(user.password_hash)
    ):
        raise HTTPException(status_code=401, detail=expired_detail)
    return Principal(
        user.id,
        user.email,
        user.name,
        user.role,
        "user_jwt",
        ["*"] if user.role == "system_admin" else user.parsed_namespaces(),
    )


async def api_key_owner_for(ctx: GatewayContext, principal: Principal) -> str | None:
    """User ID that a key minted by ``principal`` belongs to.

    A user session owns the keys it creates. A DB key passes on its own owner, so a chain of
    keys always ends at a user. Static env and dev credentials own their keys themselves
    (``None``): whoever controls the static secret controls those keys.
    """
    if principal.auth_type == "user_jwt":
        return principal.subject
    if principal.auth_type == "api_key":
        parent = await ctx.sessions.get_api_key(principal.subject)
        if parent is None:
            raise HTTPException(status_code=401, detail="Invalid or revoked API key")
        return parent.ownerUserId
    return None


def static_key_principal(
    ctx: GatewayContext, subject: str, name: str, key_type: str | None = None
) -> Principal:
    """Principal for a static env key: scoped to VOICEPLANE_STATIC_KEY_NAMESPACES."""
    return Principal(
        subject,
        "env@local",
        name,
        "operator",
        "env_key",
        ctx.settings.parsed_static_key_namespaces(),
        key_type,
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
    *,
    allow_cookie: bool = True,
) -> Principal:
    """Authenticate a client calling /v1/public/* endpoints.

    Accepts:
    - Static env public/private keys, scoped to VOICEPLANE_STATIC_KEY_NAMESPACES
    - DB-managed `pk_...` or `sk_...` API keys
    - A dashboard user JWT as Bearer, or (when ``allow_cookie``) the dashboard session cookie
    - Open access only when auth_mode == 'optional' AND no keys are configured.
    """
    token = _extract_bearer(authorization)
    cookie_jwt = _session_cookie(ctx, request) if allow_cookie else None

    # 1. Explicit Bearer token supplied -> must be valid
    if token:
        env_public = ctx.settings.parsed_public_keys()
        env_private = ctx.settings.parsed_private_keys()
        env_keys = env_public + env_private
        if env_private and verify_bearer_token(f"Bearer {token}", env_private):
            return static_key_principal(ctx, "env-private", "Env Key", key_type="private")
        if env_public and verify_bearer_token(f"Bearer {token}", env_public):
            return static_key_principal(ctx, "env-public", "Env Key", key_type="public")

        db_key = await ctx.sessions.verify_api_key(token, allowed_types=("public", "private"))
        if db_key is not None:
            return Principal(
                db_key.id,
                db_key.createdBy or "api-key",
                db_key.name,
                db_key.role,
                "api_key",
                list(db_key.allowedNamespaces or []),
                db_key.keyType,
            )

        principal = await _principal_from_user_jwt(
            ctx, token, expired_detail="Session expired or invalid"
        )
        if principal is not None:
            return principal

        # In optional mode with no static keys and no DB keys, allow arbitrary dev token
        # (e.g. official pipecatcloud Session(api_key="pk_dev_test") on local kind)
        if _dev_mode(ctx) and not env_keys and not await ctx.sessions.has_active_keys("public"):
            return Principal(
                "dev-open", "dev@voiceplane.local", "Dev Caller", "operator", "dev_open", ["*"]
            )

        raise HTTPException(status_code=401, detail="Invalid or revoked public API key")

    # 2. Dashboard cookie JWT (e.g. browser Voice Playground)
    if cookie_jwt:
        principal = await _principal_from_user_jwt(
            ctx, cookie_jwt, expired_detail="Session expired or invalid"
        )
        if principal is None:
            raise HTTPException(status_code=401, detail="Session expired or invalid")
        return principal

    # 3. No credentials provided
    env_public = ctx.settings.parsed_public_keys()
    if not _dev_mode(ctx) or env_public or await ctx.sessions.has_active_keys("public"):
        raise HTTPException(status_code=401, detail="Missing public API key")

    return Principal(
        "dev-open", "dev@voiceplane.local", "Dev Caller", "operator", "dev_open", ["*"]
    )


async def authenticate_private(
    ctx: GatewayContext,
    request: Request,
    authorization: str | None,
    min_role: str = "viewer",
) -> Principal:
    """Authenticate and RBAC-authorize a management/dashboard call (/v1/*)."""
    token = _extract_bearer(authorization)
    cookie_jwt = _session_cookie(ctx, request)
    principal: Principal | None = None

    if token:
        env_private = ctx.settings.parsed_private_keys()
        if env_private and verify_bearer_token(f"Bearer {token}", env_private):
            # Static private keys are explicit cluster-admin credentials.
            principal = Principal(
                "env-admin", "env@local", "Env Private Key", "system_admin", "env_key", ["*"]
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
                    list(db_key.allowedNamespaces or []),
                )
            else:
                principal = await _principal_from_user_jwt(
                    ctx, token, expired_detail="Session expired; please sign in"
                )
                if principal is None:
                    if (
                        _dev_mode(ctx)
                        and not env_private
                        and not await ctx.sessions.has_active_keys("private")
                    ):
                        principal = Principal(
                            "dev-admin",
                            "admin@voiceplane.local",
                            "Dev Admin",
                            "system_admin",
                            "dev_open",
                            ["*"],
                        )
                    else:
                        raise HTTPException(
                            status_code=401, detail="Invalid or missing private API key"
                        )
    elif cookie_jwt:
        principal = await _principal_from_user_jwt(
            ctx, cookie_jwt, expired_detail="Session expired; please sign in"
        )
        if principal is None:
            raise HTTPException(status_code=401, detail="Session expired; please sign in")

    if principal is None:
        env_private = ctx.settings.parsed_private_keys()
        if not _dev_mode(ctx) or env_private or await ctx.sessions.has_active_keys("private"):
            raise HTTPException(status_code=401, detail="Authentication required")
        principal = Principal(
            "dev-admin", "admin@voiceplane.local", "Dev Admin", "system_admin", "dev_open", ["*"]
        )

    enforce_min_role(principal, min_role)
    return principal


# ---------- OAuth2 / OIDC PKCE Helpers ----------


def _oauth_state_key(state: str) -> str:
    return f"voiceplane:oauth_state:{state}"


_OIDC_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_OIDC_DISCOVERY_TTL_SECONDS = 300.0


async def resolve_oauth2_endpoints(ctx: GatewayContext) -> tuple[str, str, str]:
    """Resolve (authorize_url, token_url, userinfo_url) via explicit config or OIDC discovery."""
    cfg = ctx.settings
    auth_url = cfg.oauth2_authorize_url
    token_url = cfg.oauth2_token_url
    userinfo_url = cfg.oauth2_userinfo_url

    if cfg.oauth2_issuer_url and not (auth_url and token_url and userinfo_url):
        discovery_url = f"{cfg.oauth2_issuer_url.rstrip('/')}/.well-known/openid-configuration"
        now = time.monotonic()
        cached = _OIDC_DISCOVERY_CACHE.get(discovery_url)
        if cached is not None and now < cached[0]:
            doc = cached[1]
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(discovery_url)
                resp.raise_for_status()
                doc = resp.json()
            _OIDC_DISCOVERY_CACHE[discovery_url] = (now + _OIDC_DISCOVERY_TTL_SECONDS, doc)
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

    subject = str(profile.get("sub") or profile.get("id") or "")
    if not subject:
        raise HTTPException(status_code=400, detail="OAuth2 profile did not provide a subject")
    name = str(profile.get("name") or profile.get("login") or email.split("@", 1)[0])
    raw_groups = profile.get(ctx.settings.oauth2_groups_claim) or []
    groups = [str(g) for g in raw_groups] if isinstance(raw_groups, list) else []

    norm_email = str(email).lower()
    cfg = ctx.settings
    enforce_sso_admission(
        norm_email,
        groups,
        allowed_domains=cfg.parsed_oauth2_allowed_domains(),
        admin_emails=cfg.parsed_oauth2_admin_emails(),
        group_role_map=cfg.parsed_group_role_map(),
        open_registration=cfg.oauth2_allow_open_registration,
    )
    return norm_email, name, subject, groups


def enforce_sso_admission(
    email: str,
    groups: list[str],
    *,
    allowed_domains: list[str],
    admin_emails: list[str],
    group_role_map: dict[str, str],
    open_registration: bool,
    saml: bool = False,
) -> None:
    """Admit an OAuth2/SAML identity only by allowed domain, mapped group or admin email (403).

    With allowed domains configured, an email outside them is refused outright. Admitting any
    account the IdP authenticates requires the provider's ALLOW_OPEN_REGISTRATION setting.
    """
    domain = email.split("@")[-1]
    if allowed_domains and domain not in allowed_domains:
        where = "SAML SSO on this cluster" if saml else "this cluster"
        raise HTTPException(
            status_code=403, detail=f"Email domain '{domain}' is not permitted for {where}"
        )
    admitted = (
        open_registration
        or email in admin_emails
        or bool(allowed_domains)
        or any(g in group_role_map for g in groups)
    )
    if not admitted:
        who = "This SAML identity" if saml else "This identity"
        raise HTTPException(status_code=403, detail=f"{who} is not authorized for this cluster")
