"""Signed internal traffic: v2 HMAC request signing, outbound webhook signatures, per-session
callback tokens, single-shot session completion, and runner command/session-token auth."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from voiceplane_common.auth import (
    callback_token_key,
    mint_callback_token,
    runner_callback_key,
    sign_internal_request,
    verify_internal_request,
)
from voiceplane_common.constants import TransportType
from voiceplane_common.models import ActivatePodRequest
from voiceplane_gateway.webhooks import sign_webhook_payload
from voiceplane_runner.server import AgentRunner, create_runner_app


def _verify(secret: str, body: bytes, hdrs: dict[str, str]) -> bool:
    return verify_internal_request(
        secret,
        body,
        hdrs["X-Voiceplane-Timestamp"],
        hdrs["X-Voiceplane-Signature"],
        method="POST",
        path="/cb",
        nonce_header=hdrs["X-Voiceplane-Nonce"],
        version_header=hdrs["X-Voiceplane-Sig-Version"],
    )


def test_internal_hmac_signing_and_replay_window() -> None:
    body = b'{"podName":"p1","status":"completed"}'
    headers = sign_internal_request(
        "shared-secret", body, timestamp=1700000000, method="POST", path="/cb"
    )
    # Expired timestamp (>60s skew) rejected
    assert not _verify("shared-secret", body, headers)
    fresh = sign_internal_request("shared-secret", body, method="POST", path="/cb")
    assert _verify("shared-secret", body, fresh)
    assert not _verify("wrong-secret", body, fresh)


def test_webhook_hmac_signature_format() -> None:
    headers = sign_webhook_payload(
        "whsec_abc", b'{"event":"session.started"}', timestamp=1700000000
    )
    assert headers["X-Voiceplane-Webhook-Timestamp"] == "1700000000"
    assert headers["X-Voiceplane-Webhook-Signature"].startswith("sha256=")


# Security remediation, finding H-4.
async def test_internal_callback_fail_closed_and_nonce_replay(
    tmp_path: Path, gateway_app, asgi_client, store
) -> None:
    # With no internal secret configured, callbacks fail closed.
    no_secret = dict(
        auth_mode="enforced",
        internal_auth_secret="",
        session_token_secret="session-secret-32-chars-minimum-ok",
        jwt_secret="h4-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app0 = gateway_app(**no_secret)
    async with app0.router.lifespan_context(app0), asgi_client(app0) as client:
        resp = await client.post(
            "/internal/sessions/s-x/complete",
            json={"podName": "pod-real", "status": "completed"},
        )
        assert resp.status_code in (401, 503)

    master = "h4-internal-master-secret-0123456789abcdef"
    app = gateway_app(**{**no_secret, "internal_auth_secret": master})
    path = "/internal/sessions/s-cb-1/complete"

    def signed(key: str, body: bytes) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            **sign_internal_request(key, body, method="POST", path=path),
        }

    async with app.router.lifespan_context(app):
        await store.create_session(
            "s-cb-1", "bot", "voiceplane-agents", "pod-real", "r1", "livekit"
        )
        own_key = runner_callback_key(master, "voiceplane-agents", "pod-real")
        other_key = runner_callback_key(master, "voiceplane-agents", "pod-other")
        good_tok = mint_callback_token(callback_token_key(master), "s-cb-1", "pod-real")
        body = b'{"podName": "pod-real", "status": "completed"}'
        async with asgi_client(app) as client:
            # No credentials
            assert (await client.post(path, content=body)).status_code == 401
            # Pod signature alone (the old "HMAC skips the token" bypass) is not enough
            assert (
                await client.post(path, content=body, headers=signed(own_key, body))
            ).status_code == 401
            # Token alone is not enough either
            assert (
                await client.post(
                    path,
                    content=body,
                    headers={
                        "X-Voiceplane-Callback-Token": good_tok,
                        "Content-Type": "application/json",
                    },
                )
            ).status_code == 401
            # Token minted with a runner-visible/session key is rejected
            forged = mint_callback_token(no_secret["session_token_secret"], "s-cb-1", "pod-real")
            assert (
                await client.post(
                    path,
                    content=body,
                    headers={**signed(own_key, body), "X-Voiceplane-Callback-Token": forged},
                )
            ).status_code == 401
            # Another pod's key (another tenant) cannot complete this session
            assert (
                await client.post(
                    path,
                    content=body,
                    headers={**signed(other_key, body), "X-Voiceplane-Callback-Token": good_tok},
                )
            ).status_code == 401

            # Valid token + this pod's signature succeeds, exactly once
            hdrs = {**signed(own_key, body), "X-Voiceplane-Callback-Token": good_tok}
            ok_resp = await client.post(path, content=body, headers=hdrs)
            assert ok_resp.status_code == 200 and ok_resp.json()["recorded"] is True
            # Replayed nonce rejected
            assert (await client.post(path, content=body, headers=hdrs)).status_code == 401
            # H6: a fresh but stale/duplicate completion is a no-op
            again = {**signed(own_key, body), "X-Voiceplane-Callback-Token": good_tok}
            dup = await client.post(path, content=body, headers=again)
            assert dup.status_code == 200 and dup.json()["recorded"] is False

    # v2 HMAC binds method + path + nonce
    hdrs = sign_internal_request("my-secret", b"{}", method="POST", path="/activate")
    assert verify_internal_request(
        "my-secret",
        b"{}",
        hdrs["X-Voiceplane-Timestamp"],
        hdrs["X-Voiceplane-Signature"],
        method="POST",
        path="/activate",
        nonce_header=hdrs["X-Voiceplane-Nonce"],
        version_header=hdrs["X-Voiceplane-Sig-Version"],
    )
    assert not verify_internal_request(
        "my-secret",
        b"{}",
        hdrs["X-Voiceplane-Timestamp"],
        hdrs["X-Voiceplane-Signature"],
        method="POST",
        path="/stop",  # wrong path rejected!
        nonce_header=hdrs["X-Voiceplane-Nonce"],
        version_header=hdrs["X-Voiceplane-Sig-Version"],
    )
    assert not verify_internal_request("", b"{}", "1", "sig")  # fail-closed on empty secret
    # L2: unbound v1 signatures (no method/path/nonce) are no longer accepted
    with pytest.raises(ValueError):
        sign_internal_request("my-secret", b"{}")
    assert not verify_internal_request(
        "my-secret", b"{}", hdrs["X-Voiceplane-Timestamp"], hdrs["X-Voiceplane-Signature"]
    )


# Combined security review 2026-11-24, finding H5, H6.
async def test_completion_is_single_shot_and_isolated(store, redis, k8s) -> None:
    await store.init_db()
    await store.create_session(
        "s1", "bot", "voiceplane-agents", "pod-1", "r1", "livekit", metadata={"roomName": "real"}
    )
    first = await store.complete_session(
        "s1", status="completed", runner_metrics={"roomName": "victim-room", "ttfbMs": 5}
    )
    assert first is not None
    assert first.metadata["roomName"] == "real"
    assert first.metadata["runnerMetrics"]["roomName"] == "victim-room"
    assert await store.complete_session("s1", status="error") is None

    from voiceplane_common.constants import LABEL_SESSION_ID, LABEL_STATE, PodState
    from voiceplane_gateway.pod_cache import PodCache
    from voiceplane_gateway.pool_manager import PoolManager

    pool = PoolManager(k8s, PodCache(k8s))
    k8s.add_pod(
        "ns", "pod-1", agent="bot", revision="r1", state=PodState.ACTIVE, session_id="session-B"
    )
    released = await pool.release_pod(
        session_id="session-A", namespace="ns", agent="bot", pod_name="pod-1", revision="r1"
    )
    # A stale completion cannot release a pod another session now holds.
    assert released is False
    labels = k8s.pod_labels("ns", "pod-1")
    assert labels[LABEL_SESSION_ID] == "session-B"
    assert labels[LABEL_STATE] == PodState.ACTIVE.value


# Combined security review 2026-11-24, finding M3.
async def test_runner_requires_session_token_and_command_key(asgi_client, monkeypatch) -> None:
    # configure_dev_runner() (used by CLI dev tests) sets this process-wide; it must not leak in.
    monkeypatch.delenv("VOICEPLANE_RUNNER_INSECURE_DEV", raising=False)

    async def bot(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot, pod_name="p", auto_exit_on_complete=False)
    app = create_runner_app(runner)
    async with asgi_client(app, base_url="http://runner") as c:
        # No command key configured -> fail closed
        assert (await c.post("/activate", json={})).status_code == 503
        status = await c.get("/status")
        assert status.status_code == 200 and "sessionId" not in status.json()
        assert (await c.get("/docs")).status_code in (401, 404)
        assert (await c.delete("/api/whip")).status_code == 401
        runner._active_request = ActivatePodRequest(
            sessionId="s",
            agentName="a",
            transport=TransportType.SMALLWEBRTC,
            sessionAccessToken="right-token",
        )
        assert (
            await c.delete("/api/whip", headers={"X-Voiceplane-Session-Token": "wrong"})
        ).status_code == 401
        ok = await c.delete("/api/whip", headers={"X-Voiceplane-Session-Token": "right-token"})
        assert ok.status_code == 200
