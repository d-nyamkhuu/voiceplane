"""Native Google Cloud Storage recording backend (JSON API) and its credential sources.

The credential tests run google-auth's real flows against local stand-ins: a token endpoint that
verifies the service-account JWT it receives, and a fake GKE metadata server (what Workload
Identity serves to the pod).
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from voiceplane_gateway import recording_storage as rs
from voiceplane_gateway.recording_storage import (
    GCSRecordingStorage,
    RecordingNotFoundError,
    build_recording_storage,
    google_default_token_provider,
)

SCOPE = "https://www.googleapis.com/auth/devstorage.read_write"


class _Server:
    """A local HTTP server whose handler records every request and answers from `respond`."""

    def __init__(self, respond) -> None:  # noqa: ANN001
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.errors: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.requests.append((self.command, self.path, dict(self.headers), body))
                try:
                    status, headers, payload = respond(self.command, self.path, self.headers, body)
                except Exception as exc:  # surface handler assertions in the test, not a hang-up
                    outer.errors.append(repr(exc))
                    status, headers, payload = 500, {}, repr(exc).encode()
                self.send_response(status)
                headers = {"content-type": "text/plain", **headers}
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _handle  # noqa: N815

            def log_message(self, *args: object) -> None:
                return None

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def no_ambient_google(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:  # noqa: ANN001
    """No Application Default Credentials anywhere, and no reachable metadata server."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp_path / "gcloud"))
    monkeypatch.setenv("GCE_METADATA_HOST", "127.0.0.1:9")  # discard port: refused
    monkeypatch.setenv("GCE_METADATA_IP", "127.0.0.1:9")
    monkeypatch.setenv("GCE_METADATA_TIMEOUT", "1")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)


class _MockGCS:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.seen: list[httpx.Request] = []


@pytest.fixture
def mock_gcs(monkeypatch: pytest.MonkeyPatch) -> Iterator[_MockGCS]:
    """An in-memory Cloud Storage JSON API behind httpx.MockTransport."""
    gcs = _MockGCS()
    objects, seen = gcs.objects, gcs.seen

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["authorization"].startswith("Bearer tok-")
        path = request.url.path
        if request.method == "POST" and path == "/upload/storage/v1/b/rec-bucket/o":
            assert request.url.params["uploadType"] == "media"
            objects[request.url.params["name"]] = request.content
            return httpx.Response(200, json={"name": request.url.params["name"]})
        prefix = "/storage/v1/b/rec-bucket/o/"
        assert request.url.raw_path.decode().startswith(prefix), request.url
        name = urllib.parse.unquote(request.url.raw_path.decode()[len(prefix) :].split("?")[0])
        assert "/" not in request.url.raw_path.decode()[len(prefix) :].split("?")[0]  # %2F-encoded
        if name not in objects:
            return httpx.Response(404, json={"error": {"code": 404}})
        if request.method == "DELETE":
            del objects[name]
            return httpx.Response(204)
        if request.url.params.get("alt") == "media":
            data = objects[name]
            rng = request.headers.get("range")
            if rng:
                start, end = (int(x) for x in rng.removeprefix("bytes=").split("-"))
                return httpx.Response(206, content=data[start : end + 1])
            return httpx.Response(200, content=data)
        return httpx.Response(200, json={"name": name, "size": str(len(objects[name]))})

    def client(_allow: list[str], **kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rs, "safe_async_client", client)
    yield gcs


async def test_put_stream_range_and_delete_through_the_json_api(mock_gcs: _MockGCS) -> None:
    tokens = iter(f"tok-{i}" for i in range(10))
    store = GCSRecordingStorage(bucket="rec-bucket", token_provider=lambda: next(tokens))
    audio = b"RIFF" + bytes(range(60))
    uri = await store.put(
        namespace="team a", session_id="s/1", data=audio, content_type="audio/wav"
    )
    assert uri == "gs://rec-bucket/recordings/team_a/s_1.wav"
    assert mock_gcs.objects["recordings/team_a/s_1.wav"] == audio

    stream = await store.open_stream(uri)
    assert (stream.total_size, stream.start, stream.end) == (64, 0, 63)
    assert b"".join([c async for c in stream.chunks]) == audio

    part = await store.open_stream(uri, range_header="bytes=4-9")
    assert (part.start, part.end) == (4, 9)
    assert b"".join([c async for c in part.chunks]) == audio[4:10]

    assert await store.delete(uri) is True
    assert await store.delete(uri) is False
    with pytest.raises(RecordingNotFoundError):
        await store.open_stream(uri)
    with pytest.raises(RecordingNotFoundError):
        await store.open_stream("gs://other-bucket/x.wav")
    # A token is fetched per operation, so refreshed credentials are always used.
    auth = [r.headers["authorization"] for r in mock_gcs.seen]
    assert auth[0] == "Bearer tok-0" and auth[-1] != auth[0]


def test_service_account_key_file_signs_a_jwt_for_the_storage_scope(tmp_path) -> None:  # noqa: ANN001
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()

    def respond(method: str, path: str, headers, body: bytes):  # noqa: ANN001, ANN202
        form = urllib.parse.parse_qs(body.decode())
        assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
        # google-auth always addresses the assertion to Google's token endpoint.
        claims = jwt.decode(
            form["assertion"][0],
            key.public_key(),
            algorithms=["RS256"],
            audience="https://oauth2.googleapis.com/token",
        )
        assert claims["scope"] == SCOPE
        assert claims["iss"] == "rec@proj.iam.gserviceaccount.com"
        payload = json.dumps({"access_token": "tok-sa", "expires_in": 3600}).encode()
        return 200, {"content-type": "application/json"}, payload

    server = _Server(respond)
    token_uri = f"http://127.0.0.1:{server.port}/token"
    creds = tmp_path / "credentials.json"
    creds.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "proj",
                "private_key_id": "k1",
                "private_key": pem,
                "client_email": "rec@proj.iam.gserviceaccount.com",
                "client_id": "1",
                "token_uri": token_uri,
            }
        )
    )
    try:
        provider = google_default_token_provider(str(creds))
        assert provider() == "tok-sa"
        assert provider() == "tok-sa"
        assert len(server.requests) == 1  # cached until it nears expiry
        assert not server.errors
    finally:
        server.close()


def test_workload_identity_gets_tokens_from_the_gke_metadata_server(
    no_ambient_google: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    flavor = {"metadata-flavor": "Google"}

    def respond(method: str, path: str, headers, body: bytes):  # noqa: ANN001, ANN202
        assert headers.get("Metadata-Flavor") == "Google", path
        if path.startswith("/computeMetadata/v1/instance/service-accounts/default/token"):
            scopes = urllib.parse.parse_qs(urllib.parse.urlparse(path).query).get("scopes")
            assert scopes == [SCOPE]
            payload = {"access_token": "tok-wi", "expires_in": 3599, "token_type": "Bearer"}
            return 200, {**flavor, "content-type": "application/json"}, json.dumps(payload).encode()
        if path.startswith("/computeMetadata/v1/project/project-id"):
            return 200, flavor, b"proj"
        if path.startswith("/computeMetadata/v1/instance/service-accounts/default"):
            info = {"email": "gsa@proj.iam.gserviceaccount.com", "scopes": [SCOPE],
                    "aliases": ["default"]}  # fmt: skip
            return 200, {**flavor, "content-type": "application/json"}, json.dumps(info).encode()
        return 200, flavor, b""  # the metadata server's ping endpoint

    server = _Server(respond)
    monkeypatch.setenv("GCE_METADATA_HOST", f"127.0.0.1:{server.port}")
    monkeypatch.setenv("GCE_METADATA_IP", f"127.0.0.1:{server.port}")
    try:
        provider = google_default_token_provider()
        assert provider() == "tok-wi"
        assert any("/token" in path for _m, path, _h, _b in server.requests)
        assert not server.errors
    finally:
        server.close()


def test_no_google_credentials_refuses_to_start(no_ambient_google: None) -> None:
    with pytest.raises(RuntimeError, match="GCS recording storage has no credentials"):
        GCSRecordingStorage(bucket="rec-bucket")


def test_settings_select_the_gcs_backend(tmp_path) -> None:  # noqa: ANN001
    class _S:
        recording_storage_backend = "gcs"
        recording_gcs_bucket = ""

    with pytest.raises(RuntimeError, match="VOICEPLANE_RECORDING_GCS_BUCKET is required"):
        build_recording_storage(_S())
    missing = tmp_path / "absent.json"

    class _S2(_S):
        recording_gcs_bucket = "rec-bucket"
        recording_gcs_credentials_file = str(missing)

    with pytest.raises(RuntimeError, match="no credentials"):
        build_recording_storage(_S2())
