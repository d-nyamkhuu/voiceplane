"""Gateway settings profiles shared by several integration test files.

``tests/`` is on ``sys.path`` (see tests/conftest.py), so tests import this module directly.

* Static-key profile (``STATIC_KEY_SETTINGS`` / ``static_key_settings``): enforced auth, fixed
  secrets, one static public API key (``pk-review-static-key-0123456789abcdef``), bootstrap admin
  ``admin@review.local`` and ``http://gateway.test`` as the public and internal gateway URL.
* Hardened profile (``hardened_kwargs`` / ``hardened_settings``): enforced auth with every secret
  set, SCIM, telephony and LiveKit keys configured, and ``cookie_secure`` off so that the
  ``http://test`` client keeps its session cookie. The ``hardened_gateway`` fixture in
  tests/conftest.py runs a gateway from it.
"""

from __future__ import annotations

from typing import Any

from pipecat_k8s_gateway.config import GatewaySettings

# ---------- Static-key profile ----------

STATIC_MASTER_SECRET = "review-internal-master-secret-0123456789abcdef"
STATIC_JWT_SECRET = "review-jwt-secret-0123456789abcdef-0123"
STATIC_SESSION_SECRET = "review-session-secret-0123456789abcdef"

STATIC_KEY_SETTINGS: dict[str, Any] = {
    "auth_mode": "enforced",
    "jwt_secret": STATIC_JWT_SECRET,
    "session_token_secret": STATIC_SESSION_SECRET,
    "internal_auth_secret": STATIC_MASTER_SECRET,
    "public_api_keys": "pk-review-static-key-0123456789abcdef",
    "gateway_public_url": "http://gateway.test",
    "gateway_internal_url": "http://gateway.test",
    "admin_email": "admin@review.local",
    "admin_password": "Review-Admin-Password-1",
}


def static_key_settings(**overrides: Any) -> GatewaySettings:
    return GatewaySettings(**{**STATIC_KEY_SETTINGS, **overrides})


# ---------- Hardened profile ----------

HARDENED_ADMIN_EMAIL = "admin@corp.example"
HARDENED_ADMIN_PASSWORD = "SuperSecureAdminPassword123!"
HARDENED_INTERNAL_SECRET = "probe-int-secret-32-characters-min!!!"
HARDENED_TELEPHONY_SECRET = "telephony-shared-secret-32-characters-long!!"


def hardened_kwargs(tmp_path: Any, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        auth_mode="enforced",
        gateway_public_url="http://test",
        jwt_secret="probe-jwt-secret-32-characters-minimum!",
        session_token_secret="probe-sess-secret-32-characters-min!!",
        internal_auth_secret=HARDENED_INTERNAL_SECRET,
        livekit_api_key="lk-key-probe",
        livekit_api_secret="probe-lk-secret-32-characters-minimum!",
        admin_email=HARDENED_ADMIN_EMAIL,
        admin_password=HARDENED_ADMIN_PASSWORD,
        cookie_secure=False,
        scim_enabled=True,
        telephony_auth_secret=HARDENED_TELEPHONY_SECRET,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    base.update(overrides)
    return base


def hardened_settings(tmp_path: Any, **overrides: Any) -> GatewaySettings:
    return GatewaySettings(**hardened_kwargs(tmp_path, **overrides))
