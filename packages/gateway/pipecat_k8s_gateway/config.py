"""Gateway configuration via environment variables."""

from __future__ import annotations

import json
from typing import Any

from pipecat_k8s_common.constants import DEFAULT_AGENTS_NAMESPACE
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PIPECAT_", extra="ignore")

    # Auth & RBAC
    # auth_mode: "optional" (dev/kind friendly: allows anonymous local dev admin when no credentials
    # are supplied, while still enforcing valid JWTs/API keys) or "enforced" (requires OAuth2/local
    # login or valid API key for all management endpoints).
    auth_mode: str = "optional"
    public_api_keys: str = ""
    private_api_keys: str = ""
    session_token_secret: str = "dev-insecure-session-secret-change-in-prod"
    internal_auth_secret: str = ""  # Optional HMAC-SHA256 secret for Gateway <-> Runner calls
    jwt_secret: str = "dev-insecure-jwt-secret-change-in-prod"
    jwt_ttl_seconds: int = 86400
    cookie_secure: bool = False

    # Redis sliding-window rate limits (0 disables)
    rate_limit_login_rpm: int = 20
    rate_limit_start_rpm: int = 120

    # Local admin bootstrap (enabled by default for immediate kind/self-hosted setup)
    local_auth_enabled: bool = True
    admin_email: str = "admin@pipecat.local"
    admin_password: str = "admin123"
    admin_name: str = "Cluster Admin"

    # Generic OAuth2 / OIDC (Google, GitHub, Keycloak, Authentik, Okta, Auth0, Dex)
    oauth2_enabled: bool = False
    oauth2_provider_name: str = "SSO"
    oauth2_issuer_url: str = ""  # Optional OIDC discovery base URL
    oauth2_authorize_url: str = ""
    oauth2_token_url: str = ""
    oauth2_userinfo_url: str = ""
    oauth2_client_id: str = ""
    oauth2_client_secret: str = ""
    oauth2_redirect_uri: str = ""  # Defaults to {gateway_public_url}/auth/oauth2/callback
    oauth2_scopes: str = "openid email profile"
    oauth2_allowed_domains: str = ""  # Optional comma-separated email domains
    oauth2_default_role: str = "operator"

    # Infrastructure
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "sqlite+aiosqlite:///./pipecat_sessions.db"
    agents_namespace: str = DEFAULT_AGENTS_NAMESPACE
    gateway_public_url: str = "http://localhost:8000"
    gateway_internal_url: str = "http://pipecat-gateway.pipecat-system.svc.cluster.local:8000"

    # LiveKit (separate client-facing and in-cluster URLs for kind/VPC support)
    livekit_enabled: bool = True
    livekit_url: str = "ws://localhost:7880"
    livekit_internal_url: str = "ws://pipecat-livekit.pipecat-system.svc.cluster.local:7880"
    livekit_api_key: str = "devkey"
    livekit_api_secret: str = "secret-dev-livekit-key-at-least-32-chars"

    # Daily (optional)
    daily_api_key: str = ""
    daily_api_url: str = "https://api.daily.co/v1"

    # SmallWebRTC ICE / TURN servers (JSON array)
    ice_servers_json: str = Field(
        default='[{"urls": ["stun:stun.l.google.com:19302"]}]'
    )

    # Static React dashboard directory
    dashboard_dist_dir: str = "/app/dashboard/dist"
    cors_origins: str = "*"

    def parsed_public_keys(self) -> list[str]:
        return [k.strip() for k in self.public_api_keys.split(",") if k.strip()]

    def parsed_private_keys(self) -> list[str]:
        return [k.strip() for k in self.private_api_keys.split(",") if k.strip()]

    def parsed_ice_servers(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.ice_servers_json)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def parsed_oauth2_allowed_domains(self) -> list[str]:
        return [d.strip().lower() for d in self.oauth2_allowed_domains.split(",") if d.strip()]

    def resolved_oauth2_redirect_uri(self) -> str:
        if self.oauth2_redirect_uri:
            return self.oauth2_redirect_uri
        return f"{self.gateway_public_url.rstrip('/')}/auth/oauth2/callback"
