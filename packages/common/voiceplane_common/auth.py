"""Authentication helpers: API key verification and signed one-time WebSocket session tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any


def constant_time_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def verify_bearer_token(header_value: str | None, valid_keys: list[str]) -> bool:
    """Validate an Authorization: Bearer <key> header against configured keys (fail-closed)."""
    non_empty_keys = [k for k in valid_keys if k]
    if not non_empty_keys or not header_value:
        return False
    parts = header_value.strip().split(" ", 1)
    token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else header_value
    if not token:
        return False
    return any(constant_time_compare(token, k) for k in non_empty_keys)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _sign_token(secret: str, payload: dict[str, Any]) -> str:
    """``b64url(json payload).b64url(HMAC-SHA256(secret, b64 payload))`` (no JOSE header)."""
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def mint_session_token(
    secret: str,
    session_id: str,
    agent_name: str,
    ttl_seconds: int = 120,
    namespace: str | None = None,
    token_type: str = "session",
) -> str:
    """Mint a short-lived HMAC-SHA256 signed token for WebSocket/session authentication."""
    payload: dict[str, Any] = {
        "sid": session_id,
        "ag": agent_name,
        "typ": token_type,
        "exp": int(time.time()) + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    if namespace:
        payload["ns"] = namespace
    return _sign_token(secret, payload)


def verify_session_token(
    secret: str, token: str, expected_type: str = "session"
) -> dict[str, Any] | None:
    """Verify an HMAC-SHA256 token of ``expected_type`` and return its payload if valid.

    Tokens of a different ``typ`` (for example a runner callback token presented as a
    WebSocket session token) are rejected, so token kinds can never be confused.
    """
    if not secret or not token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if payload.get("typ") != expected_type:
            return None
        return payload
    except Exception:
        return None


def hash_password(password: str) -> str:
    """Hash a plaintext password using memory-hard scrypt with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    if not stored_hash or not stored_hash.startswith("scrypt$"):
        return False
    try:
        _, salt_hex, hash_hex = stored_hash.split("$", 2)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_api_key(key_type: str = "public") -> tuple[str, str, str]:
    """Generate a new API key returning (plaintext_key, prefix, sha256_hash).

    - public keys start with `pk_`
    - private keys start with `sk_`
    """
    prefix_tag = "pk_" if key_type == "public" else "sk_"
    raw_secret = secrets.token_hex(24)
    plaintext = f"{prefix_tag}{raw_secret}"
    key_prefix = plaintext[:11]
    key_hash = hash_api_key(plaintext)
    return plaintext, key_prefix, key_hash


def hash_api_key(plaintext_key: str) -> str:
    """Return SHA-256 hex digest of an API key for secure storage and lookup."""
    return hashlib.sha256(plaintext_key.encode("utf-8")).hexdigest()


def sign_internal_request(
    secret: str,
    body: bytes,
    timestamp: int | None = None,
    *,
    method: str = "",
    path: str = "",
    nonce: str | None = None,
) -> dict[str, str]:
    """Produce v2 HMAC-SHA256 headers for Gateway <-> Runner internal calls.

    The signature binds HTTP method, path, timestamp, a random nonce and the body digest,
    preventing cross-endpoint and within-window replays. (The unbound v1 format is gone.)
    """
    if not method or not path:
        raise ValueError("sign_internal_request requires both method and path")
    ts = str(timestamp if timestamp is not None else int(time.time()))
    req_nonce = nonce or secrets.token_hex(12)
    body_hash = hashlib.sha256(body).hexdigest()
    msg = f"{ts}.{req_nonce}.{method.upper()}.{path}.{body_hash}".encode()
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        "X-Voiceplane-Timestamp": ts,
        "X-Voiceplane-Nonce": req_nonce,
        "X-Voiceplane-Sig-Version": "v2",
        "X-Voiceplane-Signature": sig,
    }


def verify_internal_request(
    secret: str,
    body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    max_skew_seconds: int = 60,
    *,
    method: str = "",
    path: str = "",
    nonce_header: str | None = None,
    version_header: str | None = None,
) -> bool:
    """Verify v2 HMAC-SHA256 internal request headers (fail-closed).

    Callers must additionally reject replayed nonces within the skew window.
    """
    if not secret:
        return False
    if not timestamp_header or not signature_header or not nonce_header:
        return False
    if version_header != "v2" or not method or not path:
        return False
    try:
        ts = int(timestamp_header)
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > max_skew_seconds:
        return False
    body_hash = hashlib.sha256(body).hexdigest()
    msg = f"{timestamp_header}.{nonce_header}.{method.upper()}.{path}.{body_hash}".encode()
    expected = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def mint_callback_token(
    secret: str,
    session_id: str,
    pod_name: str,
    ttl_seconds: int = 3900,
) -> str:
    """Mint a session- and pod-scoped HMAC callback token for Runner -> Gateway completion."""
    payload = {
        "sid": session_id,
        "pod": pod_name,
        "typ": "callback",
        "exp": int(time.time()) + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    return _sign_token(secret, payload)


def verify_callback_token(
    secret: str,
    token: str,
    expected_session_id: str,
    expected_pod_name: str,
) -> dict[str, Any] | None:
    """Verify a session-scoped callback token matches the expected session and pod."""
    if not secret or not token:
        return None
    payload = verify_session_token(secret, token, expected_type="callback")
    if not payload:
        return None
    if not constant_time_compare(str(payload.get("sid", "")), expected_session_id):
        return None
    if not constant_time_compare(str(payload.get("pod", "")), expected_pod_name):
        return None
    return payload


# ---------------------------------------------------------------------------
# Key derivation (C1): the cluster master secret never leaves the control plane.
# Each runner pod only receives keys derived for that exact pod, one per direction,
# and callback tokens are signed with a key no runner ever sees.
# ---------------------------------------------------------------------------

_KDF_SEPARATOR = "\x1f"


def derive_key(master_secret: str, purpose: str, *context: str) -> str:
    """Derive an independent hex key from ``master_secret`` for ``purpose`` and ``context``."""
    if not master_secret:
        raise ValueError("master secret is required for key derivation")
    msg = _KDF_SEPARATOR.join((purpose, *context)).encode("utf-8")
    return hmac.new(master_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def runner_command_key(master_secret: str, namespace: str, pod_name: str) -> str:
    """Key the gateway uses to sign /activate and /stop for one pod (pod verifies with it)."""
    return derive_key(master_secret, "voiceplane-runner-command-v1", namespace, pod_name)


def runner_callback_key(master_secret: str, namespace: str, pod_name: str) -> str:
    """Key one pod uses to sign its completion callback (gateway recomputes it)."""
    return derive_key(master_secret, "voiceplane-runner-callback-v1", namespace, pod_name)


def pool_demand_key(master_secret: str) -> str:
    """Key the Operator signs its ``GET /internal/pool/demand`` polls with."""
    return derive_key(master_secret, "pool-demand")


def callback_token_key(master_secret: str) -> str:
    """Key for minting session-bound callback tokens; never given to any runner."""
    return derive_key(master_secret, "voiceplane-callback-token-v1")
