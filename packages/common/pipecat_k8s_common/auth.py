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


def mint_session_token(
    secret: str,
    session_id: str,
    agent_name: str,
    ttl_seconds: int = 120,
    namespace: str | None = None,
) -> str:
    """Mint a short-lived HMAC-SHA256 signed token for WebSocket/session authentication."""
    payload: dict[str, Any] = {
        "sid": session_id,
        "ag": agent_name,
        "exp": int(time.time()) + ttl_seconds,
        "jti": secrets.token_hex(8),
    }
    if namespace:
        payload["ns"] = namespace
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_session_token(secret: str, token: str) -> dict[str, Any] | None:
    """Verify an HMAC-SHA256 session token and return its payload if valid and unexpired."""
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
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
    """Produce HMAC-SHA256 headers for Gateway <-> Runner internal service-to-service calls.

    When ``method`` or ``path`` is provided, emits v2 headers binding HTTP method, path,
    timestamp, random nonce, and body digest to prevent cross-endpoint and within-window replays.
    """
    ts = str(timestamp if timestamp is not None else int(time.time()))
    if method or path:
        req_nonce = nonce or secrets.token_hex(12)
        body_hash = hashlib.sha256(body).hexdigest()
        msg = f"{ts}.{req_nonce}.{method.upper()}.{path}.{body_hash}".encode()
        sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return {
            "X-Pipecat-Timestamp": ts,
            "X-Pipecat-Nonce": req_nonce,
            "X-Pipecat-Sig-Version": "v2",
            "X-Pipecat-Signature": sig,
        }
    msg = ts.encode("ascii") + b"." + body
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {"X-Pipecat-Timestamp": ts, "X-Pipecat-Signature": sig}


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
    """Verify HMAC-SHA256 internal request headers with replay-window protection (fail-closed)."""
    if not secret:
        return False
    if not timestamp_header or not signature_header:
        return False
    try:
        ts = int(timestamp_header)
    except ValueError:
        return False
    if abs(int(time.time()) - ts) > max_skew_seconds:
        return False
    if version_header == "v2" or nonce_header:
        if not nonce_header:
            return False
        body_hash = hashlib.sha256(body).hexdigest()
        msg = f"{timestamp_header}.{nonce_header}.{method.upper()}.{path}.{body_hash}".encode()
    else:
        msg = timestamp_header.encode("ascii") + b"." + body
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
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_callback_token(
    secret: str,
    token: str,
    expected_session_id: str,
    expected_pod_name: str,
) -> dict[str, Any] | None:
    """Verify a session-scoped callback token matches the expected session and pod."""
    if not secret or not token:
        return None
    payload = verify_session_token(secret, token)
    if not payload or payload.get("typ") != "callback":
        return None
    if not constant_time_compare(str(payload.get("sid", "")), expected_session_id):
        return None
    if not constant_time_compare(str(payload.get("pod", "")), expected_pod_name):
        return None
    return payload
