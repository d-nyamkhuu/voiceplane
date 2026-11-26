"""S3 recording storage credentials: static keys, temporary session tokens and the AWS chain.

The SigV4 signature is checked against botocore's own S3 signer, so a session token (or any other
change to the canonical request) cannot silently produce requests AWS would reject.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import httpx
import pytest
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from voiceplane_gateway import recording_storage as rs
from voiceplane_gateway.recording_storage import S3Credentials, S3RecordingStorage


@pytest.fixture
def no_ambient_aws(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """An environment with no AWS credentials anywhere (and no instance metadata lookups)."""
    for var in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_ROLE_ARN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))


def _botocore_authorization(
    creds: S3Credentials, *, url: str, body: bytes, content_type: str
) -> tuple[str, str]:
    request = AWSRequest(
        method="PUT",
        url=url,
        data=body,  # botocore hashes the body itself
        headers={"content-type": content_type},
    )
    S3SigV4Auth(Credentials(creds.access_key, creds.secret_key, creds.token or None), "s3",
                "eu-west-1").add_auth(request)  # fmt: skip
    return request.headers["Authorization"], request.headers["X-Amz-Date"]


@pytest.mark.parametrize("token", ["", "FwoGZXIvYXdzE-temporary-session-token"])
def test_signature_matches_botocore_with_and_without_a_session_token(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    creds = S3Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", token)
    store = S3RecordingStorage(
        bucket="rec-bucket", region="eu-west-1", access_key="unused", secret_key="unused"
    )
    url, host, canonical_uri = store._object_url("recordings/ns/s1.wav")
    payload_hash = hashlib.sha256(b"RIFF").hexdigest()
    expected, amz_date = _botocore_authorization(
        creds, url=url, body=b"RIFF", content_type="audio/wav"
    )

    frozen = datetime.strptime(amz_date, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return frozen

    monkeypatch.setattr(rs, "datetime", _Frozen)
    headers = store._sign_headers(
        method="PUT",
        host=host,
        canonical_uri=canonical_uri,
        payload_hash=payload_hash,
        extra_headers={"content-type": "audio/wav"},
        credentials=creds,
    )
    assert headers["Authorization"] == expected
    if token:
        assert headers["x-amz-security-token"] == token
    else:
        assert "x-amz-security-token" not in headers


def test_static_keys_carry_an_optional_session_token() -> None:
    store = S3RecordingStorage(
        bucket="b", access_key="AKID", secret_key="SECRET", session_token="TOKEN"
    )
    headers = store._sign_headers(
        method="GET", host="b.s3.us-east-1.amazonaws.com", canonical_uri="/k", payload_hash="x"
    )
    assert headers["x-amz-security-token"] == "TOKEN"
    assert (
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token"
        in (headers["Authorization"])
    )


def test_without_static_keys_the_aws_chain_supplies_temporary_credentials(
    no_ambient_aws: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The same variables IRSA/Pod Identity end up providing, read through botocore's chain.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ASIATEMP")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "temp-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "temp-token")
    store = S3RecordingStorage(bucket="b")
    import asyncio

    creds = asyncio.run(store._credentials())
    assert creds == S3Credentials("ASIATEMP", "temp-secret", "temp-token")


def test_no_credentials_anywhere_refuses_to_start_instead_of_sending_unsigned_requests(
    no_ambient_aws: None,
) -> None:
    with pytest.raises(RuntimeError, match="has no credentials"):
        S3RecordingStorage(bucket="b")


def test_half_a_static_key_pair_is_refused() -> None:
    with pytest.raises(RuntimeError, match="both an access key and a secret key"):
        S3RecordingStorage(bucket="b", access_key="AKID")


async def test_every_request_signs_with_the_providers_current_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued = iter([S3Credentials(f"ASIA{i}", f"secret{i}", f"token{i}") for i in range(10)])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": "4"})
        return httpx.Response(200, content=b"RIFF")

    def client(_allow: list[str], **kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rs, "safe_async_client", client)
    store = S3RecordingStorage(bucket="b", credential_provider=lambda: next(issued))
    uri = await store.put(namespace="ns", session_id="s1", data=b"RIFF", content_type="audio/wav")
    stream = await store.open_stream(uri)
    assert b"".join([c async for c in stream.chunks]) == b"RIFF"
    assert await store.delete(uri) is True

    # PUT, then HEAD + GET (one resolution per open_stream), then DELETE: rotated each time.
    tokens = [r.headers["x-amz-security-token"] for r in seen]
    assert tokens == ["token0", "token1", "token1", "token2"]
    assert seen[0].headers["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=ASIA0/")
