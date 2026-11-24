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
    # auth_mode: "enforced" (production default: requires OAuth2/local login or valid API key
    # for all management and public endpoints) or "optional" (local dev only).
    auth_mode: str = "enforced"
    production_mode: bool = False
    public_api_keys: str = ""
    private_api_keys: str = ""
    session_token_secret: str = "dev-insecure-session-secret-change-in-prod"
    internal_auth_secret: str = ""  # Required HMAC-SHA256 secret for Gateway <-> Runner calls
    telephony_auth_secret: str = ""  # Optional shared secret for /ws/{provider} telephony ingress
    twilio_auth_token: str = ""  # Optional Twilio Auth Token for X-Twilio-Signature validation
    jwt_secret: str = "dev-insecure-jwt-secret-change-in-prod"
    jwt_ttl_seconds: int = 86400
    cookie_secure: bool = False

    # Network & SSRF Security
    trusted_proxies: str = ""  # Comma-separated IPs/CIDRs trusted to supply X-Forwarded-For
    allowed_internal_hosts: str = ""  # Optional allowlist for on-prem internal LLM/STT/TTS/webhooks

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
    oauth2_groups_claim: str = "groups"
    oauth2_group_role_map_json: str = "{}"  # e.g. {"voice-admins":"admin","voice-devs":"operator"}
    oauth2_group_namespace_map_json: str = "{}"  # e.g. {"team-sales":["pipecat-sales"]}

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

    # SmallWebRTC / Generic WebRTC ICE / TURN servers (JSON array or dynamic credentials URL)
    # Optional internal_ice_servers_json allows separate pod-facing TURN URLs in kind/NAT setups.
    ice_servers_json: str = Field(
        default='[{"urls": ["stun:stun.l.google.com:19302"]}]'
    )
    internal_ice_servers_json: str = ""
    ice_credentials_url: str = ""

    # SIP Direct (Pipecat SIPTransport / baresip) defaults
    sip_default_domain: str = ""
    sip_default_user: str = "pipecat"
    sip_default_transport: str = "udp"

    # MOQ (Media over QUIC / WebTransport) relay URLs
    moq_relay_url: str = ""
    moq_internal_relay_url: str = ""
    moq_verify_ssl: bool = True

    # Direct Python bot.py deployment base image & runtime extensible AI provider catalog
    default_runner_image: str = "pipecat-k8s/runner-base:dev"
    extra_providers_json: str = ""
    extra_providers_file: str = ""

    # Optional static React dashboard directory (disabled by default; Nginx serves SPA in K8s)
    dashboard_dist_dir: str = ""
    cors_origins: str = ""  # Defaults to gateway_public_url (never wildcard with credentials)

    def parsed_public_keys(self) -> list[str]:
        return [k.strip() for k in self.public_api_keys.split(",") if k.strip()]

    def parsed_private_keys(self) -> list[str]:
        return [k.strip() for k in self.private_api_keys.split(",") if k.strip()]

    def parsed_trusted_proxies(self) -> list[str]:
        return [p.strip() for p in self.trusted_proxies.split(",") if p.strip()]

    def parsed_allowed_internal_hosts(self) -> list[str]:
        return [h.strip() for h in self.allowed_internal_hosts.split(",") if h.strip()]

    def parsed_cors_origins(self) -> list[str]:
        explicit = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        if explicit:
            return explicit
        return [self.gateway_public_url.rstrip("/")]

    def parsed_ice_servers(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.ice_servers_json)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def parsed_internal_ice_servers(self) -> list[dict[str, Any]]:
        if self.internal_ice_servers_json.strip():
            try:
                data = json.loads(self.internal_ice_servers_json)
                if isinstance(data, list):
                    return data
            except Exception:
                pass
        return self.parsed_ice_servers()

    def parsed_oauth2_allowed_domains(self) -> list[str]:
        return [d.strip().lower() for d in self.oauth2_allowed_domains.split(",") if d.strip()]

    def resolved_oauth2_redirect_uri(self) -> str:
        if self.oauth2_redirect_uri:
            return self.oauth2_redirect_uri
        return f"{self.gateway_public_url.rstrip('/')}/auth/oauth2/callback"

    def parsed_group_role_map(self) -> dict[str, str]:
        try:
            data = json.loads(self.oauth2_group_role_map_json)
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def parsed_group_namespace_map(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self.oauth2_group_namespace_map_json)
            if not isinstance(data, dict):
                return {}
            return {
                str(k): [str(ns) for ns in v]
                for k, v in data.items()
                if isinstance(v, list)
            }
        except Exception:
            return {}
