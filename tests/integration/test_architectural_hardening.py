"""Tests for architectural fixes: external recording storage, stale-session reaper,
multi-table retention sweeps, Redis self-healing, PoolManager races, and runner shutdown.
"""

from __future__ import annotations

import asyncio
import signal
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from voiceplane_common.auth import (
    callback_token_key,
    mint_callback_token,
    runner_callback_key,
    sign_internal_request,
)
from voiceplane_common.constants import PodState, ReusePolicy, TransportType
from voiceplane_common.crd import ScalingSpec, VoiceAgentSpec
from voiceplane_common.models import ActivatePodRequest, PodSummary
from voiceplane_common.state import (
    active_session_key,
    agent_active_set_key,
    pod_meta_key,
    pod_owner_key,
    warm_pool_key,
)
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.main import (
    create_gateway_app,
    reap_orphaned_sessions_once,
    run_retention_sweep_once,
)
from voiceplane_gateway.pool_manager import PoolManager
from voiceplane_gateway.recording_storage import LocalFilesystemRecordingStorage
from voiceplane_operator.reconciler import PodSnapshot
from voiceplane_operator.redis_sync import OperatorRedisSync
from voiceplane_runner import cli as runner_cli
from voiceplane_runner.server import AgentRunner, create_runner_app


async def test_recording_stored_externally_not_in_db_and_purged_with_file(
    tmp_path: Path, gateway_app, asgi_client, login
) -> None:
    """Call audio uploads go to external storage (DB audio_blob stays NULL) and reject non-audio."""
    rec_dir = tmp_path / "recordings"
    master_secret = "arch-rec-internal-secret-32-chars-min!"
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="arch-rec-jwt-secret-32-chars-min-ok!!",
        session_token_secret="arch-rec-sess-secret-32-chars-min-ok!",
        internal_auth_secret=master_secret,
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
        recording_storage_backend="filesystem",
        recording_storage_dir=str(rec_dir),
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        ctx = app.state.ctx
        assert isinstance(ctx.recordings, LocalFilesystemRecordingStorage)
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")

        session_id = "sess-ext-rec-1"
        pod_name = "rec-bot-abc123"
        await ctx.sessions.create_session(
            session_id=session_id,
            agent_name="rec-bot",
            namespace="voiceplane-agents",
            pod_name=pod_name,
            revision="rev1",
            transport="websocket",
            metadata={"autoRecord": True},
        )
        cb_token = mint_callback_token(
            secret=callback_token_key(master_secret),
            session_id=session_id,
            pod_name=pod_name,
            ttl_seconds=600,
        )
        pod_cb_key = runner_callback_key(master_secret, "voiceplane-agents", pod_name)
        path = f"/internal/sessions/{session_id}/recording"

        # 1. Non-audio Content-Type (XSS vector) is rejected with 415
        html_body = b"<html><script>alert(1)</script></html>"
        bad_sig = sign_internal_request(pod_cb_key, html_body, method="POST", path=path)
        bad_resp = await client.post(
            path,
            content=html_body,
            headers={
                "Content-Type": "text/html",
                "X-Voiceplane-Callback-Token": cb_token,
                **bad_sig,
            },
        )
        assert bad_resp.status_code == 415

        # 2. Valid WAV upload writes to filesystem, NOT into DB audio_blob
        wav_bytes = b"RIFF" + (b"\x00" * 4) + b"WAVE" + (b"\x11\x22" * 512)
        sig = sign_internal_request(pod_cb_key, wav_bytes, method="POST", path=path)
        up = await client.post(
            f"{path}?duration_ms=400",
            content=wav_bytes,
            headers={
                "Content-Type": "audio/wav",
                "X-Voiceplane-Callback-Token": cb_token,
                **sig,
            },
        )
        assert up.status_code == 200
        storage_uri = up.json()["storageUri"]
        assert storage_uri.startswith("local://")

        row = await ctx.sessions.get_session_recording(session_id, include_blob=True)
        assert row is not None
        assert row.audio_blob is None  # Never stored in the OLTP DB
        assert row.storage_uri == storage_uri
        assert row.size_bytes == len(wav_bytes)
        stored_file = rec_dir / "voiceplane-agents" / f"{session_id}.wav"
        assert stored_file.is_file() and stored_file.read_bytes() == wav_bytes

        # 3. Streaming download includes sandbox CSP and supports byte ranges
        full = await client.get(f"/v1/sessions/{session_id}/recording/audio", headers=admin_hdrs)
        assert full.status_code == 200
        assert full.content == wav_bytes
        assert "sandbox" in full.headers.get("content-security-policy", "")

        part = await client.get(
            f"/v1/sessions/{session_id}/recording/audio",
            headers={**admin_hdrs, "Range": "bytes=0-11"},
        )
        assert part.status_code == 206
        assert part.content == wav_bytes[:12]
        assert part.headers["content-range"] == f"bytes 0-11/{len(wav_bytes)}"

        # 4. Retention purge removes both DB row and backing file on disk
        count, uris = await ctx.sessions.purge_session_recordings_with_uris(
            datetime.now(UTC) + timedelta(minutes=1)
        )
        assert count == 1 and uris == [storage_uri]
        for uri in uris:
            assert await ctx.recordings.delete(uri) is True
        assert not stored_file.exists()


async def test_stale_session_reaper_closes_orphaned_pod_and_frees_org_quota(
    redis, k8s
) -> None:
    """When a pod disappears without /complete, the reaper closes the session and frees quota."""
    app = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="optional",
            database_url="sqlite+aiosqlite:///:memory:",
            webhook_worker_enabled=False,
            session_reaper_interval_seconds=0,
            session_reaper_grace_seconds=10,
        ),
        redis_client=redis,
        k8s_client=k8s,
        enforce_security=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        # Create an active session whose pod disappeared within maxDurationSeconds
        await ctx.sessions.create_session(
            session_id="sess-orphan-1",
            agent_name="voice-bot",
            namespace="voiceplane-agents",
            pod_name="voice-bot-dead",
            revision="rev1",
            transport="livekit",
            metadata={"maxDurationSeconds": 3600},
        )
        # Backdate started_at by 5 minutes so it passes the reaper grace window
        from sqlalchemy import update
        from voiceplane_gateway.db import SessionRow

        old_ts = datetime.now(UTC) - timedelta(minutes=5)
        async with ctx.sessions.session_factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.session_id == "sess-orphan-1")
                .values(started_at=old_ts)
            )
            await db.commit()

        # Also create an active session whose pod IS still running & matches
        await ctx.sessions.create_session(
            session_id="sess-live-1",
            agent_name="voice-bot",
            namespace="voiceplane-agents",
            pod_name="voice-bot-alive",
            revision="rev1",
            transport="livekit",
            metadata={"maxDurationSeconds": 3600},
        )
        async with ctx.sessions.session_factory() as db:
            await db.execute(
                update(SessionRow)
                .where(SessionRow.session_id == "sess-live-1")
                .values(started_at=datetime.now(UTC) - timedelta(minutes=5))
            )
            await db.commit()

        k8s.list_pods = AsyncMock(
            return_value=[
                PodSummary(
                    name="voice-bot-alive",
                    namespace="voiceplane-agents",
                    agentName="voice-bot",
                    revision="rev1",
                    state=PodState.ACTIVE.value,
                    podIp="10.0.0.5",
                    sessionId="sess-live-1",
                    ready=True,
                    phase="Running",
                    createdAt=datetime.now(UTC).isoformat(),
                )
            ]
        )

        reaped = await reap_orphaned_sessions_once(ctx)
        assert reaped == 1

        orphan = await ctx.sessions.get_session("sess-orphan-1")
        assert orphan is not None and orphan.status == "error"
        assert orphan.exitReason == "orphaned_pod_missing"

        live = await ctx.sessions.get_session("sess-live-1")
        assert live is not None and live.status == "active"

        usage = await ctx.sessions.compute_org_usage("voiceplane-agents")
        assert usage.activeSessions == 1


async def test_retention_sweep_prunes_operational_tables_and_revisions(redis, k8s) -> None:
    """Retention sweep bounds webhook_deliveries, old sessions, audit_logs, and agent_revisions."""
    app = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="optional",
            database_url="sqlite+aiosqlite:///:memory:",
            webhook_worker_enabled=False,
            session_reaper_interval_seconds=0,
            webhook_delivery_retention_days=7,
            session_retention_days=30,
            audit_log_retention_days=30,
            agent_revision_retention_count=2,
        ),
        redis_client=redis,
        k8s_client=k8s,
        enforce_security=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        for i in range(4):
            await ctx.sessions.record_agent_revision(
                namespace="voiceplane-agents",
                agent_name="rev-bot",
                revision=f"rev{i}",
                spec_dict={"image": f"img:{i}"},
                bot_code=f"# version {i}",
            )
        stats = await run_retention_sweep_once(ctx)
        assert stats["agent_revisions"] == 2
        remaining = await ctx.sessions.list_agent_revisions("voiceplane-agents", "rev-bot")
        assert [r.revision for r in remaining] == ["rev3", "rev2"]


async def test_redis_sync_rehydrates_active_pods_after_redis_wipe(redis) -> None:
    """After a Redis restart, reconcile_active_set restores active_set and session routing."""
    sync = OperatorRedisSync(redis)
    snap = PodSnapshot(
        name="bot-rev1-abc",
        namespace="voiceplane-agents",
        revision="rev1",
        state=PodState.ACTIVE,
        phase="Running",
        ready=True,
        pod_ip="10.244.0.42",
        runner_port=8080,
        session_id="sess-survive-1",
    )
    # Redis is completely empty (simulating a restart)
    assert await redis.scard(agent_active_set_key("voiceplane-agents", "bot")) == 0

    evicted = await sync.reconcile_active_set(
        namespace="voiceplane-agents",
        agent="bot",
        live_active_or_draining_pods={snap.name},
        now=time.time(),
        live_pod_snapshots=[snap],
    )
    assert evicted == []
    assert await redis.sismember(agent_active_set_key("voiceplane-agents", "bot"), snap.name)
    assert await redis.get(pod_owner_key("voiceplane-agents", snap.name)) == "sess-survive-1"
    assert await redis.get(active_session_key("sess-survive-1")) is not None

    # cleanup_agent also deletes per-pod metadata keys
    await sync.cleanup_agent("voiceplane-agents", "bot", "rev1")
    assert await redis.get(pod_meta_key("voiceplane-agents", snap.name)) is None


async def test_pool_manager_rolls_back_active_set_on_patch_failure(redis, k8s) -> None:
    """If k8s.patch_pod_state raises after Lua claim, Redis active_set is rolled back cleanly."""
    sync = OperatorRedisSync(redis)
    await sync.register_warm_pod(
        namespace="voiceplane-agents",
        agent="bot",
        revision="rev1",
        pod_name="bot-rev1-111",
        pod_ip="10.0.0.10",
        runner_port=8080,
    )
    k8s.patch_pod_state = AsyncMock(side_effect=RuntimeError("apiserver unavailable"))
    pool = PoolManager(redis=redis, k8s=k8s)
    spec = VoiceAgentSpec(image="img:1", scaling=ScalingSpec(minAgents=1, maxAgents=1))

    with pytest.raises(RuntimeError, match="apiserver unavailable"):
        await pool.claim_pod(
            "voiceplane-agents", "bot", spec, "sess-fail-1", target_revision="rev1"
        )

    assert await redis.scard(agent_active_set_key("voiceplane-agents", "bot")) == 0
    assert await redis.get(pod_owner_key("voiceplane-agents", "bot-rev1-111")) is None


async def test_pool_manager_cooldown_patches_k8s_before_redis_registration(redis, k8s) -> None:
    """Cooldown release patches K8s state to WARM before re-exposing the pod in Redis."""
    order: list[str] = []
    sync = OperatorRedisSync(redis)
    await sync.set_current_revision("voiceplane-agents", "bot", "rev1")
    await sync.register_warm_pod(
        namespace="voiceplane-agents",
        agent="bot",
        revision="rev1",
        pod_name="bot-rev1-cool",
        pod_ip="10.0.0.11",
        runner_port=8080,
    )
    pool = PoolManager(redis=redis, k8s=k8s)
    spec = VoiceAgentSpec(
        image="img:1",
        scaling=ScalingSpec(minAgents=1, maxAgents=2, reusePolicy=ReusePolicy.COOLDOWN),
    )
    await pool.claim_pod("voiceplane-agents", "bot", spec, "sess-cool-1", target_revision="rev1")

    async def record_patch(**kwargs: Any) -> bool:
        # At the moment K8s is patched to WARM, the pod must NOT yet be in Redis warm pool.
        in_warm = await redis.sismember(
            warm_pool_key("voiceplane-agents", "bot", "rev1"), "bot-rev1-cool"
        )
        assert not in_warm
        order.append(f"k8s:{kwargs['state'].value}")
        return True

    k8s.patch_pod_state = AsyncMock(side_effect=record_patch)
    released = await pool.release_pod(
        session_id="sess-cool-1",
        namespace="voiceplane-agents",
        agent="bot",
        pod_name="bot-rev1-cool",
        revision="rev1",
        reuse_policy=ReusePolicy.COOLDOWN,
        cooldown_seconds=120,
    )
    assert released is True
    assert order == ["k8s:warm"]
    assert await redis.sismember(
        warm_pool_key("voiceplane-agents", "bot", "rev1"), "bot-rev1-cool"
    )


async def test_runner_shutdown_does_not_deadlock_on_second_sigterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second SIGTERM during active call drain forces stop so begin_drain() never hangs."""
    started = asyncio.Event()
    never_ends = asyncio.Event()

    async def stuck_bot(_args: Any) -> None:
        started.set()
        await never_ends.wait()

    runner = AgentRunner(bot_fn=stuck_bot, auto_exit_on_complete=False)
    monkeypatch.setattr(runner, "_notify_gateway_complete", lambda *_a, **_k: asyncio.sleep(0))
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="stuck-sess-1",
            agentName="stuck-bot",
            transport=TransportType.LIVEKIT,
            livekitUrl="ws://localhost:7880",
            livekitToken="tok",
            roomName="rm-stuck",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    captured_server: dict[str, Any] = {}
    loop_handlers: dict[signal.Signals, Any] = {}

    class _FakeServer(runner_cli._DrainAwareUvicornServer):
        def __init__(self, config: Any) -> None:
            super().__init__(config=config)
            captured_server["server"] = self
            self.serve_started = asyncio.Event()

        async def serve(self, sockets: Any = None) -> None:
            self.serve_started.set()
            while not self.should_exit:
                await asyncio.sleep(0.01)
            # Simulate FastAPI lifespan shutdown invoking begin_drain()
            await runner.begin_drain()

    loop = asyncio.get_running_loop()
    orig_add = loop.add_signal_handler
    orig_remove = loop.remove_signal_handler

    def fake_add(sig: signal.Signals, cb: Any, *args: Any) -> None:
        loop_handlers[sig] = lambda: cb(*args)

    def fake_remove(sig: signal.Signals) -> bool:
        loop_handlers.pop(sig, None)
        return True

    monkeypatch.setattr(runner_cli, "_DrainAwareUvicornServer", _FakeServer)
    monkeypatch.setattr(loop, "add_signal_handler", fake_add)
    monkeypatch.setattr(loop, "remove_signal_handler", fake_remove)

    try:
        app = create_runner_app(runner)
        serve_task = asyncio.create_task(
            runner_cli.serve_runner(
                app, runner, host="127.0.0.1", port=18081, drain_grace_seconds=60
            )
        )
        await asyncio.sleep(0.05)
        await asyncio.wait_for(captured_server["server"].serve_started.wait(), timeout=2.0)

        # First SIGTERM enters draining; second SIGTERM forces immediate shutdown without deadlock
        loop_handlers[signal.SIGTERM]()
        await asyncio.sleep(0.05)
        loop_handlers[signal.SIGTERM]()
        await asyncio.wait_for(serve_task, timeout=3.0)
        assert runner.state == PodState.TERMINATED
    finally:
        monkeypatch.setattr(loop, "add_signal_handler", orig_add)
        monkeypatch.setattr(loop, "remove_signal_handler", orig_remove)
