"""Gateway configuration via environment variables."""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from voiceplane_common.constants import DEFAULT_AGENTS_NAMESPACE

logger = logging.getLogger("voiceplane_gateway.config")

# Values that have ever been published as chart/application defaults. A gateway that still
# runs with any of these is trivially compromised, so startup refuses them (C2).
KNOWN_INSECURE_SECRET_VALUES: frozenset[str] = frozenset(
    {
        "admin123",
        "changeme",
        "devkey",
        "secret",
        "secret-dev-livekit-key-at-least-32-chars",
        "dev-insecure-session-secret-change-in-prod",
        "dev-insecure-jwt-secret-change-in-prod",
        "dev-insecure-internal-secret-change-in-prod",
    }
)
MIN_SECRET_LENGTH = 32


# Static API keys hard-coded by local/kind scripts; never valid on a real install (E2).
_KNOWN_DEV_API_KEYS = frozenset({"dev-token", "pk_dev_test", "sk_dev_test", "changeme"})


def _split_csv(raw: str, *, lower: bool = False) -> list[str]:
    """Comma-separated setting -> stripped, non-empty items (optionally lower-cased)."""
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return [item.lower() for item in items] if lower else items


def _parsed_json(raw: str, expected: type) -> Any:
    """JSON setting -> value of type ``expected``, or None if blank, invalid or another type."""
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, expected) else None


def _str_map(raw: str) -> dict[str, str]:
    return {str(k): str(v) for k, v in (_parsed_json(raw, dict) or {}).items()}


def _list_map(raw: str) -> dict[str, list[str]]:
    data = _parsed_json(raw, dict) or {}
    return {str(k): [str(ns) for ns in v] for k, v in data.items() if isinstance(v, list)}


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VOICEPLANE_", extra="ignore")

    # Auth & RBAC
    # auth_mode: "enforced" (requires OAuth2/local login or a valid API key for all management
    # and public endpoints) or "optional" (anonymous local development access). Any other value
    # is rejected at startup, so a typo can never open the control plane (H4).
    auth_mode: Literal["enforced", "optional"] = "enforced"
    # Interactive OpenAPI docs (/docs, /redoc, /openapi.json). None = enabled only when
    # auth_mode="optional" and disabled by default in enforced production installs.
    enable_docs: bool | None = None
    production_mode: bool = False
    # Escape hatch for throwaway local runs only: skip the startup refusal of empty/short/
    # published secrets. Never set this on a reachable deployment.
    allow_insecure_defaults: bool = False
    public_api_keys: str = ""
    private_api_keys: str = ""
    # Namespaces that static public keys (and the telephony shared secret) may act in.
    # Empty = only the default agents namespace; "*" must be set explicitly (M8).
    static_key_namespaces: str = ""
    session_token_secret: str = ""
    internal_auth_secret: str = ""  # Required master secret for Gateway <-> Runner key derivation
    telephony_auth_secret: str = ""  # Optional shared secret for /ws/{provider} telephony ingress
    twilio_auth_token: str = ""  # Optional Twilio Auth Token for X-Twilio-Signature validation
    jwt_secret: str = ""
    jwt_ttl_seconds: int = 86400
    cookie_secure: bool = True

    # Network & SSRF Security
    trusted_proxies: str = ""  # Comma-separated IPs/CIDRs trusted to supply X-Forwarded-For
    # Shared secret the dashboard nginx sends as X-Voiceplane-Proxy-Secret; when set, the gateway
    # only honours X-Forwarded-For on requests carrying it (M7).
    proxy_shared_secret: str = ""
    allowed_internal_hosts: str = ""  # Optional allowlist for on-prem internal LLM/STT/TTS/webhooks
    # Prometheus metrics are served on this separate, unrouted port (0 disables) (M6).
    metrics_port: int = 9090

    # Redis sliding-window rate limits (0 disables)
    rate_limit_login_rpm: int = 20
    # C1: call timeline events & recordings are deleted this many days after their session started.
    # 0 keeps them forever (not recommended).
    session_event_retention_days: int = Field(default=30, ge=0)
    # Retention for operational tables so SQLite/Postgres storage stays bounded.
    webhook_delivery_retention_days: int = Field(default=30, ge=0)
    session_retention_days: int = Field(default=90, ge=0)
    audit_log_retention_days: int = Field(default=365, ge=0)
    agent_revision_retention_count: int = Field(default=50, ge=0)
    # Stale/orphaned active-session reaper (0 disables)
    session_reaper_interval_seconds: int = Field(default=60, ge=0)
    session_reaper_grace_seconds: int = Field(default=90, ge=10)
    rate_limit_start_rpm: int = 120

    # External call recording storage (never stores WAV BLOBs in the OLTP database)
    recording_storage_backend: Literal["filesystem", "s3", "gcs"] = "filesystem"
    recording_storage_dir: str = ""  # Empty = <sqlite_dir>/recordings or /data/recordings
    recording_s3_bucket: str = ""
    recording_s3_region: str = "us-east-1"
    recording_s3_endpoint: str = ""
    recording_s3_access_key: str = ""
    recording_s3_secret_key: str = ""
    # Optional, with static temporary keys. Without access/secret keys the gateway uses the AWS
    # credential chain (IRSA, EKS Pod Identity, AWS_* env, instance role).
    recording_s3_session_token: str = ""
    recording_s3_prefix: str = "recordings"
    # Google Cloud Storage (JSON API). No key file = Application Default Credentials (GKE
    # Workload Identity). Endpoint override for an emulator or Private Service Connect.
    recording_gcs_bucket: str = ""
    recording_gcs_prefix: str = "recordings"
    recording_gcs_endpoint: str = ""
    recording_gcs_credentials_file: str = ""

    # Durable DB-backed outbound webhook delivery worker
    webhook_worker_enabled: bool = True
    webhook_poll_interval_seconds: float = Field(default=1.0, gt=0)
    webhook_batch_size: int = Field(default=10, ge=1, le=200)
    webhook_max_attempts: int = Field(default=5, ge=1, le=20)
    webhook_lease_seconds: int = Field(default=60, ge=5, le=600)
    # GW-6: deliveries in flight at once per replica, and per webhook endpoint (so one slow
    # tenant endpoint cannot occupy the whole pool).
    webhook_concurrency: int = Field(default=32, ge=1, le=1000)
    webhook_per_endpoint_concurrency: int = Field(default=4, ge=1, le=100)
    # DB-4: retention deletes run in batches of this many rows, committing in between.
    retention_delete_batch_size: int = Field(default=10_000, ge=100, le=100_000)

    # Local admin bootstrap (enabled by default for immediate kind/self-hosted setup)
    local_auth_enabled: bool = True
    admin_email: str = "admin@voiceplane.local"
    admin_password: str = ""  # Empty: a random one is generated and logged once at bootstrap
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
    # Role for admitted users that match no mapped group. "viewer" cannot run code (H3).
    oauth2_default_role: Literal["viewer", "operator", "admin"] = "viewer"
    # Identities bootstrapped as system_admin on first SSO login (never "first user wins").
    oauth2_admin_emails: str = ""
    # Admit any account the IdP authenticates. Off: require allowed domains or a group map.
    oauth2_allow_open_registration: bool = False
    oauth2_groups_claim: str = "groups"
    oauth2_group_role_map_json: str = "{}"  # e.g. {"voice-admins":"admin","voice-devs":"operator"}
    oauth2_group_namespace_map_json: str = "{}"  # e.g. {"team-sales":["voiceplane-sales"]}

    # Enterprise SAML 2.0 SP (Okta, Microsoft Entra ID, Google Workspace, Ping, Keycloak)
    saml_enabled: bool = False
    saml_provider_name: str = "Enterprise SSO"
    saml_sp_entity_id: str = ""  # Defaults to {gateway_public_url}/auth/saml/metadata
    saml_acs_url: str = ""  # Defaults to {gateway_public_url}/auth/saml/acs
    saml_idp_entity_id: str = ""
    saml_idp_sso_url: str = ""
    saml_idp_x509_cert: str = ""  # Pinned IdP X.509 signing certificate (PEM or base64)
    saml_attribute_email: str = "email"
    saml_attribute_name: str = "name"
    saml_attribute_groups: str = "groups"
    saml_allowed_domains: str = ""
    saml_default_role: Literal["viewer", "operator", "admin"] = "viewer"
    saml_admin_emails: str = ""
    saml_allow_open_registration: bool = False
    saml_group_role_map_json: str = "{}"
    saml_group_namespace_map_json: str = "{}"
    saml_clock_skew_seconds: int = 120
    # IdP-initiated sign-on (a response that answers no AuthnRequest) cannot be bound to the
    # browser and enables login CSRF, so it is refused unless explicitly enabled (A3).
    saml_allow_idp_initiated: bool = False

    # SCIM 2.0 Automated User Provisioning (Okta, Entra ID, JumpCloud)
    scim_enabled: bool = True
    scim_bearer_token: str = ""  # Optional static SCIM bearer token (DB tokens also supported)
    scim_default_role: Literal["viewer", "operator", "admin"] = "viewer"
    scim_default_namespace: str = ""  # Defaults to agents_namespace

    # Infrastructure
    redis_url: str = "redis://localhost:6379/0"
    # Credentials kept out of the URL (the chart passes them from a Secret, not in the pod spec);
    # credentials embedded in redis_url take precedence when both are given.
    redis_username: str = ""
    redis_password: str = ""
    # Bounded, blocking Redis pool (a full pool waits up to redis_pool_timeout instead of
    # failing every call on the replica) and socket timeouts so a stalled Valkey can't hang
    # session start or the background loops.
    redis_max_connections: int = Field(default=200, ge=10)
    redis_pool_timeout_seconds: float = Field(default=5.0, gt=0)
    redis_socket_timeout_seconds: float = Field(default=10.0, gt=0)
    # Timeout for every Kubernetes API call the gateway makes (kubernetes_asyncio has none).
    k8s_request_timeout_seconds: float = Field(default=30.0, gt=0)
    # Cold-start waiters allowed at once on this replica; beyond it /start gets 503 + Retry-After.
    max_cold_start_waiters: int = Field(default=500, ge=1)
    # How long the preStop drain waits for proxied WebSocket calls to end (0 = don't wait).
    shutdown_drain_seconds: int = Field(default=0, ge=0)
    # Create the maxUnavailable-0 active-calls PDB in tenant namespaces (chart:
    # pdb.activeAgents.enabled). Off lets node drains proceed without waiting for calls.
    tenant_active_calls_pdb_enabled: bool = True
    database_url: str = "sqlite+aiosqlite:///./voiceplane_sessions.db"
    # Database password kept out of database_url (the chart passes it from a Secret, so any
    # character works without URL-encoding); a password embedded in database_url takes precedence.
    database_password: str = ""
    # RES-5: SQLAlchemy pool per gateway replica (PostgreSQL only). Size it so
    # replicas x (pool + overflow) stays below max_connections, or put PgBouncer in front.
    db_pool_size: int = Field(default=5, ge=1, le=200)
    db_max_overflow: int = Field(default=10, ge=0, le=200)
    # DB-7: dashboard totals and analytics are cached per scope for this long (0 disables).
    db_stats_cache_seconds: float = Field(default=10.0, ge=0, le=600)
    agents_namespace: str = DEFAULT_AGENTS_NAMESPACE

    # Per-tenant Kubernetes provisioning (H2, H7, M2). The gateway binds these ClusterRoles in
    # each tenant namespace instead of holding cluster-wide workload permissions.
    control_plane_namespace: str = "voiceplane-system"
    gateway_service_account: str = ""
    operator_service_account: str = ""
    gateway_tenant_clusterrole: str = ""
    operator_tenant_clusterrole: str = ""
    tenant_resource_quota_json: str = ""  # ResourceQuota spec.hard map
    tenant_limit_range_json: str = ""  # LimitRange spec.limits list
    agent_network_policy_spec_json: str = ""  # NetworkPolicy spec applied in every tenant ns
    gateway_public_url: str = "http://localhost:8000"
    gateway_internal_url: str = "http://voiceplane-gateway.voiceplane-system.svc.cluster.local:8000"

    # LiveKit (separate client-facing and in-cluster URLs for kind/VPC support)
    livekit_enabled: bool = True
    livekit_egress_enabled: bool = False
    livekit_url: str = "ws://localhost:7880"
    livekit_internal_url: str = "ws://voiceplane-livekit.voiceplane-system.svc.cluster.local:7880"
    livekit_api_key: str = ""
    livekit_api_secret: str = ""

    # Daily (optional)
    daily_api_key: str = ""
    daily_api_url: str = "https://api.daily.co/v1"

    # SmallWebRTC / Generic WebRTC ICE / TURN servers (JSON array or dynamic credentials URL)
    # Optional internal_ice_servers_json allows separate pod-facing TURN URLs in kind/NAT setups.
    ice_servers_json: str = Field(default='[{"urls": ["stun:stun.l.google.com:19302"]}]')
    internal_ice_servers_json: str = ""
    ice_credentials_url: str = ""
    # coturn REST API ("use-auth-secret"): the gateway mints short-lived TURN credentials
    # per session instead of handing every browser one static long-term user (M5).
    turn_shared_secret: str = ""
    turn_urls: str = ""  # comma-separated client-facing turn:/turns: URLs
    internal_turn_urls: str = ""  # comma-separated pod-facing turn: URLs (defaults to turn_urls)
    turn_credential_ttl_seconds: int = 3600

    # SIP Direct (Pipecat SIPTransport / baresip) defaults
    sip_default_domain: str = ""
    sip_default_user: str = "voiceplane"
    sip_default_transport: str = "udp"

    # MOQ (Media over QUIC / WebTransport) relay URLs
    moq_relay_url: str = ""
    moq_internal_relay_url: str = ""
    moq_verify_ssl: bool = True

    # Direct Python bot.py deployment base image & runtime extensible AI provider catalog
    # E1: fully qualified; the chart always sets VOICEPLANE_DEFAULT_RUNNER_IMAGE explicitly.
    default_runner_image: str = "ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0"
    extra_providers_json: str = ""
    extra_providers_file: str = ""

    # Optional static React dashboard directory (disabled by default; Nginx serves SPA in K8s)
    dashboard_dist_dir: str = ""
    cors_origins: str = ""  # Defaults to gateway_public_url (never wildcard with credentials)

    def parsed_static_key_namespaces(self) -> list[str]:
        return _split_csv(self.static_key_namespaces) or [self.agents_namespace]

    def parsed_oauth2_admin_emails(self) -> list[str]:
        return _split_csv(self.oauth2_admin_emails, lower=True)

    def parsed_turn_urls(self) -> list[str]:
        return _split_csv(self.turn_urls)

    def parsed_internal_turn_urls(self) -> list[str]:
        return _split_csv(self.internal_turn_urls) or self.parsed_turn_urls()

    def parsed_tenant_resource_quota(self) -> dict[str, Any] | None:
        return _parsed_json(self.tenant_resource_quota_json, dict)

    def parsed_tenant_limit_range(self) -> list[Any] | None:
        return _parsed_json(self.tenant_limit_range_json, list)

    def parsed_agent_network_policy_spec(self) -> dict[str, Any] | None:
        return _parsed_json(self.agent_network_policy_spec_json, dict)

    def security_problems(self) -> list[str]:
        """Configuration that must not reach a running gateway (C2, H3, H4)."""
        problems: list[str] = []
        required = {
            "VOICEPLANE_JWT_SECRET": self.jwt_secret,
            "VOICEPLANE_SESSION_TOKEN_SECRET": self.session_token_secret,
            "VOICEPLANE_INTERNAL_AUTH_SECRET": self.internal_auth_secret,
        }
        if self.livekit_enabled:
            required["VOICEPLANE_LIVEKIT_API_SECRET"] = self.livekit_api_secret
        optional = {
            "VOICEPLANE_TELEPHONY_AUTH_SECRET": self.telephony_auth_secret,
            "VOICEPLANE_PROXY_SHARED_SECRET": self.proxy_shared_secret,
            "VOICEPLANE_TURN_SHARED_SECRET": self.turn_shared_secret,
            "VOICEPLANE_SCIM_BEARER_TOKEN": self.scim_bearer_token,
        }
        for name, value in required.items():
            if not value:
                problems.append(f"{name} is not set")
        for name, value in {**required, **optional}.items():
            if not value:
                continue
            if value in KNOWN_INSECURE_SECRET_VALUES or value.startswith("dev-insecure"):
                problems.append(f"{name} is a published default value")
            elif len(value) < MIN_SECRET_LENGTH:
                problems.append(f"{name} is shorter than {MIN_SECRET_LENGTH} characters")
        # E2: static keys grant system_admin (private) or session starts (public) on their
        # namespaces, so they get the same strength rules as the platform secrets.
        for env_name, keys in (
            ("VOICEPLANE_PRIVATE_API_KEYS", self.parsed_private_keys()),
            ("VOICEPLANE_PUBLIC_API_KEYS", self.parsed_public_keys()),
        ):
            for idx, key in enumerate(keys, start=1):
                if key in KNOWN_INSECURE_SECRET_VALUES or key in _KNOWN_DEV_API_KEYS:
                    problems.append(f"{env_name} entry {idx} is a published default value")
                elif len(key) < MIN_SECRET_LENGTH:
                    problems.append(
                        f"{env_name} entry {idx} is shorter than {MIN_SECRET_LENGTH} characters"
                    )
        if self.auth_mode == "optional":
            problems.append(
                "VOICEPLANE_AUTH_MODE=optional grants anonymous system_admin access while no "
                "private key exists; use 'enforced'"
            )
        if self.livekit_enabled and self.livekit_api_key in KNOWN_INSECURE_SECRET_VALUES:
            problems.append("VOICEPLANE_LIVEKIT_API_KEY is a published default value")
        if self.local_auth_enabled and self.admin_password in KNOWN_INSECURE_SECRET_VALUES:
            problems.append("VOICEPLANE_ADMIN_PASSWORD is a published default value")
        if (
            self.oauth2_enabled
            and not self.oauth2_allow_open_registration
            and not self.parsed_oauth2_allowed_domains()
            and not self.parsed_group_role_map()
            and not self.parsed_oauth2_admin_emails()
        ):
            problems.append(
                "OAuth2 is enabled without VOICEPLANE_OAUTH2_ALLOWED_DOMAINS, a group role map or "
                "VOICEPLANE_OAUTH2_ADMIN_EMAILS (set "
                "VOICEPLANE_OAUTH2_ALLOW_OPEN_REGISTRATION=true "
                "to admit every IdP account deliberately)"
            )
        if self.saml_enabled:
            if not self.saml_idp_sso_url or not self.saml_idp_entity_id:
                problems.append(
                    "SAML is enabled without VOICEPLANE_SAML_IDP_SSO_URL and "
                    "VOICEPLANE_SAML_IDP_ENTITY_ID"
                )
            if not self.saml_idp_x509_cert.strip():
                problems.append(
                    "SAML is enabled without a pinned VOICEPLANE_SAML_IDP_X509_CERT certificate"
                )
            if (
                not self.saml_allow_open_registration
                and not self.parsed_saml_allowed_domains()
                and not self.parsed_saml_group_role_map()
                and not self.parsed_saml_admin_emails()
            ):
                problems.append(
                    "SAML is enabled without VOICEPLANE_SAML_ALLOWED_DOMAINS, a SAML group role "
                    "map or VOICEPLANE_SAML_ADMIN_EMAILS (set "
                    "VOICEPLANE_SAML_ALLOW_OPEN_REGISTRATION=true "
                    "to admit every IdP account deliberately)"
                )
        return problems

    def enforce_security(self) -> None:
        """Refuse to start with insecure configuration unless explicitly allowed."""
        problems = self.security_problems()
        if not problems:
            return
        if self.allow_insecure_defaults:
            for problem in problems:
                logger.warning("INSECURE CONFIGURATION (allowed): %s", problem)
            return
        raise RuntimeError("Refusing to start with insecure configuration: " + "; ".join(problems))

    def parsed_public_keys(self) -> list[str]:
        return _split_csv(self.public_api_keys)

    def parsed_private_keys(self) -> list[str]:
        return _split_csv(self.private_api_keys)

    def parsed_trusted_proxies(self) -> list[str]:
        return _split_csv(self.trusted_proxies)

    def parsed_allowed_internal_hosts(self) -> list[str]:
        return _split_csv(self.allowed_internal_hosts)

    def parsed_cors_origins(self) -> list[str]:
        return _split_csv(self.cors_origins) or [self.gateway_public_url.rstrip("/")]

    def parsed_ice_servers(self) -> list[dict[str, Any]]:
        return _parsed_json(self.ice_servers_json, list) or []

    def parsed_internal_ice_servers(self) -> list[dict[str, Any]]:
        internal = _parsed_json(self.internal_ice_servers_json, list)
        return internal if internal is not None else self.parsed_ice_servers()

    def parsed_oauth2_allowed_domains(self) -> list[str]:
        return _split_csv(self.oauth2_allowed_domains, lower=True)

    def resolved_oauth2_redirect_uri(self) -> str:
        if self.oauth2_redirect_uri:
            return self.oauth2_redirect_uri
        return f"{self.gateway_public_url.rstrip('/')}/auth/oauth2/callback"

    def parsed_group_role_map(self) -> dict[str, str]:
        return _str_map(self.oauth2_group_role_map_json)

    def parsed_group_namespace_map(self) -> dict[str, list[str]]:
        return _list_map(self.oauth2_group_namespace_map_json)

    def resolved_saml_sp_entity_id(self) -> str:
        if self.saml_sp_entity_id.strip():
            return self.saml_sp_entity_id.strip()
        return f"{self.gateway_public_url.rstrip('/')}/auth/saml/metadata"

    def resolved_saml_acs_url(self) -> str:
        if self.saml_acs_url.strip():
            return self.saml_acs_url.strip()
        return f"{self.gateway_public_url.rstrip('/')}/auth/saml/acs"

    def resolved_scim_base_url(self) -> str:
        return f"{self.gateway_public_url.rstrip('/')}/scim/v2"

    def parsed_saml_allowed_domains(self) -> list[str]:
        return _split_csv(self.saml_allowed_domains, lower=True)

    def parsed_saml_admin_emails(self) -> list[str]:
        return _split_csv(self.saml_admin_emails, lower=True)

    def parsed_saml_group_role_map(self) -> dict[str, str]:
        return _str_map(self.saml_group_role_map_json)

    def parsed_saml_group_namespace_map(self) -> dict[str, list[str]]:
        return _list_map(self.saml_group_namespace_map_json)

    def docs_enabled(self) -> bool:
        """Return whether OpenAPI endpoints (/docs, /redoc, /openapi.json) are enabled."""
        if self.enable_docs is not None:
            return self.enable_docs
        return self.auth_mode != "enforced"
