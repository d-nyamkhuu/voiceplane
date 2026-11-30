"""Gateway API routes: tenant scope of users and keys, image-less and canary deploys, projects,
recording uploads, the LiveKit SIP webhook, session listing and SCIM."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from unittest.mock import AsyncMock

import jwt
import pytest
from fastapi import HTTPException
from voiceplane_common.constants import (
    canary_code_configmap_name,
)
from voiceplane_common.crd import (
    CanarySpec,
    SessionSpec,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_gateway.auth_service import Principal, can_manage_scoped_resource
from voiceplane_gateway.k8s_client import AgentSpecConflictError
from voiceplane_gateway.main import run_org_usage_reconcile_once
from voiceplane_gateway.routes.private import _parse_session_cursor
from voiceplane_gateway.routes.public import (
    _select_release_track,
)
from voiceplane_gateway.transports.livekit import livekit_room_lock_key

_TEST_SETTINGS = {
    "auth_mode": "enforced",
    "jwt_secret": "gw-review-jwt-secret-32-chars-min!!",
    "session_token_secret": "gw-review-sess-secret-32-chars-min!",
    "internal_auth_secret": "gw-review-int-secret-32-chars-min!!",
    "admin_email": "sysadmin@voiceplane.local",
    "admin_password": "StrongAdminPassword123!",
}


# ---------- empty-scope users & API keys restricted to system_admin / *-admin ----------


def test_can_manage_scoped_resource_rejects_empty_scope_for_non_wildcard_and_non_admin() -> None:
    tenant_admin = Principal(
        subject="u1",
        email="ta@b.example",
        name="TA",
        role="admin",
        auth_type="jwt",
        allowed_namespaces=["org-b"],
    )
    wildcard_operator = Principal(
        subject="u2",
        email="wo@example",
        name="WO",
        role="operator",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )
    wildcard_admin = Principal(
        subject="u3",
        email="wa@example",
        name="WA",
        role="admin",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )
    sys_admin = Principal(
        subject="u4",
        email="sa@example",
        name="SA",
        role="system_admin",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )

    assert can_manage_scoped_resource(tenant_admin, "operator", []) is False
    assert can_manage_scoped_resource(tenant_admin, "admin", []) is False
    assert can_manage_scoped_resource(wildcard_operator, "operator", []) is False
    assert can_manage_scoped_resource(wildcard_admin, "operator", []) is True
    assert can_manage_scoped_resource(sys_admin, "admin", []) is True


async def test_api_blocks_cross_tenant_takeover_and_key_leak_of_empty_scope_records(
    gateway_app, asgi_client, login
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        sys_hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        org_a = (
            await client.post(
                "/v1/projects",
                json={"name": "org-a", "namespace": "org-a"},
                headers=sys_hdrs,
            )
        ).json()
        await client.post(
            "/v1/projects",
            json={"name": "org-b", "namespace": "org-b"},
            headers=sys_hdrs,
        )

        # Create victim user + API key in org-a
        victim = (
            await client.post(
                "/v1/admin/users",
                json={
                    "email": "victim@org-a.example",
                    "name": "Victim",
                    "role": "operator",
                    "password": "VictimPassword123!",
                    "allowedNamespaces": ["org-a"],
                },
                headers=sys_hdrs,
            )
        ).json()
        victim_key = (
            await client.post(
                "/v1/api-keys",
                json={
                    "name": "victim-secret-key",
                    "keyType": "public",
                    "role": "operator",
                    "allowedNamespaces": ["org-a"],
                },
                headers=sys_hdrs,
            )
        ).json()

        # Create tenant admin and tenant viewer in org-b
        await client.post(
            "/v1/admin/users",
            json={
                "email": "admin@org-b.example",
                "name": "OrgBAdmin",
                "role": "admin",
                "password": "OrgBAdminPassword123!",
                "allowedNamespaces": ["org-b"],
            },
            headers=sys_hdrs,
        )
        await client.post(
            "/v1/admin/users",
            json={
                "email": "viewer@org-b.example",
                "name": "OrgBViewer",
                "role": "viewer",
                "password": "OrgBViewerPassword123!",
                "allowedNamespaces": ["org-b"],
            },
            headers=sys_hdrs,
        )

        # Delete org-a -> victim and victim_key now have allowedNamespaces == []
        del_proj = await client.delete(f"/v1/projects/{org_a['id']}", headers=sys_hdrs)
        assert del_proj.status_code == 200

        b_admin_hdrs = await login(client, "admin@org-b.example", "OrgBAdminPassword123!")
        b_viewer_hdrs = await login(client, "viewer@org-b.example", "OrgBViewerPassword123!")

        # Org-b admin must NOT list, modify, or delete empty-scope victim user
        users_res = await client.get("/v1/admin/users", headers=b_admin_hdrs)
        assert users_res.status_code == 200
        assert victim["id"] not in {u["id"] for u in users_res.json()}

        patch_res = await client.patch(
            f"/v1/admin/users/{victim['id']}",
            json={"password": "HijackedPassword123!", "allowedNamespaces": ["org-b"]},
            headers=b_admin_hdrs,
        )
        assert patch_res.status_code == 403

        del_user_res = await client.delete(f"/v1/admin/users/{victim['id']}", headers=b_admin_hdrs)
        assert del_user_res.status_code == 403

        # Org-b viewer and admin must NOT see victim's empty-scope revoked API key
        for hdrs in (b_viewer_hdrs, b_admin_hdrs):
            keys_res = await client.get("/v1/api-keys?includeRevoked=true", headers=hdrs)
            assert keys_res.status_code == 200
            assert victim_key["id"] not in {k["id"] for k in keys_res.json()}

        # system_admin still lists and manages empty-scope records
        sys_users = await client.get("/v1/admin/users", headers=sys_hdrs)
        assert victim["id"] in {u["id"] for u in sys_users.json()}
        sys_keys = await client.get("/v1/api-keys?includeRevoked=true", headers=sys_hdrs)
        assert victim_key["id"] in {k["id"] for k in sys_keys.json()}


# ---------- image-less --bot-file deploys & canaries ----------


async def test_imageless_bot_code_upsert_and_canary_succeed(
    gateway_app, asgi_client, login
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")

        # Upsert with empty image + valid botCode -> substitutes default_runner_image
        res = await client.post(
            "/v1/agents",
            json={"name": "inline-bot", "spec": {"image": ""}, "botCode": "x = 1\n"},
            headers=hdrs,
        )
        assert res.status_code == 200, res.text
        assert res.json()["spec"]["image"] == app.state.ctx.settings.default_runner_image

        # Canary with empty image + valid botCode -> substitutes default_runner_image
        can = await client.put(
            "/v1/agents/inline-bot/canary",
            json={"weight": 25, "spec": {"image": ""}, "botCode": "x = 2\n"},
            headers=hdrs,
        )
        assert can.status_code == 200, can.text
        assert can.json()["spec"]["canary"]["image"] == app.state.ctx.settings.default_runner_image

        # Empty image WITHOUT botCode is still rejected with HTTP 422
        bad = await client.post(
            "/v1/agents",
            json={"name": "no-image-bot", "spec": {"image": ""}},
            headers=hdrs,
        )
        assert bad.status_code == 422


# ---------- canary ConfigMap deleted ONLY after upsert_agent succeeds ----------


async def test_canary_configmap_kept_when_upsert_agent_conflicts(
    gateway_app, asgi_client, login, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        dep = await client.post(
            "/v1/agents",
            json={
                "name": "cm-bot",
                "spec": {"image": "repo/bot:v1"},
                "botCode": "v = 1\n",
            },
            headers=hdrs,
        )
        assert dep.status_code == 200
        first_rev = dep.json()["revision"]

        can = await client.put(
            "/v1/agents/cm-bot/canary",
            json={"weight": 50, "spec": {"image": "repo/bot:v2"}, "botCode": "v = 2\n"},
            headers=hdrs,
        )
        assert can.status_code == 200
        cm_key = ("voiceplane-agents", canary_code_configmap_name("cm-bot"))
        assert cm_key in k8s.configmaps

        orig_upsert = k8s.upsert_agent
        conflict = AsyncMock(side_effect=AgentSpecConflictError("generation mismatch"))

        # 1. Promote conflict -> canary CM must remain intact
        monkeypatch.setattr(k8s, "upsert_agent", conflict)
        r_prom = await client.post("/v1/agents/cm-bot/canary/promote", headers=hdrs)
        assert r_prom.status_code == 409
        assert cm_key in k8s.configmaps

        # 2. Rollback conflict -> canary CM must remain intact
        r_rb = await client.post(
            "/v1/agents/cm-bot/rollback", json={"revision": first_rev}, headers=hdrs
        )
        assert r_rb.status_code == 409
        assert cm_key in k8s.configmaps

        # 3. Weight-0 abort conflict -> canary CM must remain intact
        r_ab = await client.put("/v1/agents/cm-bot/canary", json={"weight": 0}, headers=hdrs)
        assert r_ab.status_code == 409
        assert cm_key in k8s.configmaps

        # Once upsert_agent succeeds, weight-0 abort deletes the canary CM
        monkeypatch.setattr(k8s, "upsert_agent", orig_upsert)
        r_ab_ok = await client.put("/v1/agents/cm-bot/canary", json={"weight": 0}, headers=hdrs)
        assert r_ab_ok.status_code == 200
        assert cm_key not in k8s.configmaps


# ---------- usage reconcile runs even with retention=0 ----------


async def test_usage_reconcile_task_starts_when_all_retention_settings_are_zero(
    gateway_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gateway_app(
        **_TEST_SETTINGS,
        session_event_retention_days=0,
        webhook_delivery_retention_days=0,
        session_retention_days=0,
        audit_log_retention_days=0,
        agent_revision_retention_count=0,
    )
    async with app.router.lifespan_context(app):
        names = {t.get_name() for t in asyncio.all_tasks()}
        assert "voiceplane-usage-reconcile" in names
        assert "voiceplane-retention-sweep" not in names

        called_with: list[int | None] = []

        async def _rec(*, session_retention_days=None, **_kw):  # noqa: ANN001
            called_with.append(session_retention_days)
            return 0

        monkeypatch.setattr(app.state.ctx.sessions, "reconcile_org_usage", _rec)
        await run_org_usage_reconcile_once(app.state.ctx)
        assert called_with == [0]


# ---------- create_project rejects duplicate name before creating K8s NS ----------


async def test_create_project_checks_duplicate_name_and_cleans_up_on_integrity_error(
    gateway_app, asgi_client, login, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        ok = await client.post(
            "/v1/projects",
            json={"name": "acme-corp", "namespace": "acme-1"},
            headers=hdrs,
        )
        assert ok.status_code == 200, ok.text

        # Duplicate name with a NEW namespace must fail 409 WITHOUT creating the K8s namespace
        dup = await client.post(
            "/v1/projects",
            json={"name": "acme-corp", "namespace": "acme-leaked"},
            headers=hdrs,
        )
        assert dup.status_code == 409
        assert "acme-leaked" not in k8s.namespaces

        # Concurrent race: DB insert raises IntegrityError -> 409 AND newly created NS is deleted
        monkeypatch.setattr(
            app.state.ctx.sessions,
            "create_project",
            AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("unique"))),
        )
        race = await client.post(
            "/v1/projects",
            json={"name": "race-org", "namespace": "race-ns"},
            headers=hdrs,
        )
        assert race.status_code == 409
        assert "race-ns" not in k8s.namespaces


# ---------- recording upload authenticates before acquiring upload semaphore ----------


async def test_unauthenticated_recording_upload_does_not_acquire_semaphore(
    gateway_app, asgi_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.routes.internal as internal_mod

    # Replace semaphore with an already-exhausted 0-slot semaphore (any acquire would deadlock)
    exhausted = asyncio.Semaphore(0)
    monkeypatch.setattr(internal_mod, "_RECORDING_UPLOAD_SLOTS", exhausted)

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        res = await asyncio.wait_for(
            client.post(
                "/internal/sessions/unknown-sess/recording",
                content=b"RIFF....WAVE",
                headers={
                    "Content-Type": "audio/wav",
                    "X-Voiceplane-Callback-Token": "forged-token",
                },
            ),
            timeout=1.5,
        )
        assert res.status_code == 401


# ---------- LiveKit SIP webhook sip.ruleID, room lock, maxDurationSeconds ----------


async def test_livekit_sip_webhook_ignores_dialout_and_locked_room_and_records_max_dur(
    gateway_app, asgi_client, login, register_warm_pod, redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    lk_key = "lk-m10-key"
    lk_secret = "lk-m10-secret-32-chars-minimum-ok!"
    app = gateway_app(
        **_TEST_SETTINGS,
        livekit_enabled=True,
        livekit_api_key=lk_key,
        livekit_api_secret=lk_secret,
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod", AsyncMock(return_value=None)
    )

    def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
        raw = json.dumps(payload).encode("utf-8")
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        now = int(time.time())
        tok = jwt.encode(
            {"iss": lk_key, "nbf": now - 5, "exp": now + 60, "sha256": sha},
            lk_secret,
            algorithm="HS256",
        )
        return raw, {"Authorization": tok, "Content-Type": "application/json"}

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        spec = VoiceAgentSpec(
            image="repo/bot:v1",
            session=SessionSpec(maxDurationSeconds=600),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "sip-bot", "spec": spec.model_dump(mode="json")},
            headers=hdrs,
        )
        rev = dep.json()["revision"]
        await register_warm_pod("voiceplane-agents", "sip-bot", rev, "sip-pod-1", current=True)
        await register_warm_pod("voiceplane-agents", "sip-bot", rev, "sip-pod-2", current=True)

        app.state.ctx.livekit.list_sip_dispatch_rules = AsyncMock(
            return_value=[
                {
                    "sip_dispatch_rule_id": "SDR_inbound_1",
                    "rule": {"dispatch_rule_individual": {"room_prefix": "voiceplane-agents"}},
                    "metadata": json.dumps(
                        {"agentName": "sip-bot", "namespace": "voiceplane-agents"}
                    ),
                }
            ]
        )

        # 1. Dial-out / warm-transfer SIP participant without sip.ruleID is ignored (no RPC call!)
        raw1, h1 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "voiceplane-agents_dialout-1"},
                "participant": {
                    "identity": "pstn-1234",
                    "kind": "SIP",
                    "attributes": {"sip.callID": "call-dialout"},
                },
            }
        )
        r1 = await client.post("/internal/livekit/webhook", content=raw1, headers=h1)
        assert r1.status_code == 200
        assert r1.json()["dispatched"] is False
        app.state.ctx.livekit.list_sip_dispatch_rules.assert_not_awaited()

        # 2. Room holding livekit_room_lock_key is ignored even with sip.ruleID
        await redis.set(livekit_room_lock_key("voiceplane-agents_active-room"), "existing-sess")
        raw2, h2 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "voiceplane-agents_active-room"},
                "participant": {
                    "identity": "consult-1",
                    "kind": "SIP",
                    "attributes": {"sip.callID": "call-2", "sip.ruleID": "SDR_inbound_1"},
                },
            }
        )
        r2 = await client.post("/internal/livekit/webhook", content=raw2, headers=h2)
        assert r2.status_code == 200
        assert r2.json()["dispatched"] is False
        assert r2.json()["reason"] == "already_dispatched"

        # 3. Genuine inbound SIP with sip.ruleID dispatches AND saves maxDurationSeconds
        raw3, h3 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "sip-inbound-call-99"},
                "participant": {
                    "identity": "sip_+15551112222",
                    "kind": "SIP",
                    "attributes": {
                        "sip.callID": "call-3",
                        "sip.ruleID": "SDR_inbound_1",
                        "sip.phoneNumber": "+15551112222",
                    },
                },
            }
        )
        r3 = await client.post("/internal/livekit/webhook", content=raw3, headers=h3)
        assert r3.status_code == 200
        body3 = r3.json()
        assert body3["dispatched"] is True
        sess = await app.state.ctx.sessions.get_session(body3["sessionId"])
        assert sess is not None
        assert sess.metadata.get("maxDurationSeconds") == 600


# ---------- _select_release_track & get_agent_canary metrics ----------


async def test_canary_select_and_metrics_track_effective_revision_after_secret_rotation(
    gateway_app, asgi_client, login, k8s
) -> None:
    base_spec = VoiceAgentSpec(
        image="repo/bot:v1",
        secretRefs=["api-keys"],
        secretDigests={"api-keys": "digest-v1"},
    )
    canary_rev_orig = "canrev0001"
    spec_before = base_spec.model_copy(
        update={
            "canary": CanarySpec(
                revision=canary_rev_orig,
                weight=50,
                image="repo/bot:v2",
                secretRefs=["api-keys"],
            )
        }
    )
    spec_after = spec_before.model_copy(update={"secretDigests": {"api-keys": "digest-v2"}})

    eff_before = compute_canary_revision(spec_before)
    eff_after = compute_canary_revision(spec_after)
    assert eff_before is not None and eff_after is not None
    assert eff_after != eff_before
    assert eff_after != canary_rev_orig

    # _select_release_track must return compute_canary_revision(spec), NOT raw canary.revision
    rev, track = _select_release_track(spec_after, canary_header="canary")
    assert track == "canary"
    assert rev == eff_after

    # GET /v1/agents/{name}/canary aggregates metrics across BOTH declared and effective revisions
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        await k8s.upsert_agent("m12-bot", spec_after, namespace="voiceplane-agents")
        store = app.state.ctx.sessions

        # 1 session on original canary.revision, 2 sessions on rotated effective canary revision
        await store.create_session(
            session_id="s-old-can",
            agent_name="m12-bot",
            namespace="voiceplane-agents",
            pod_name="p1",
            revision=canary_rev_orig,
            transport="websocket",
        )
        await store.complete_session("s-old-can", status="completed")

        for sid in ("s-new-can-1", "s-new-can-2"):
            await store.create_session(
                session_id=sid,
                agent_name="m12-bot",
                namespace="voiceplane-agents",
                pod_name="p2",
                revision=eff_after,
                transport="websocket",
            )
            await store.complete_session(sid, status="completed")

        # 1 session on stable revision
        await store.create_session(
            session_id="s-stable",
            agent_name="m12-bot",
            namespace="voiceplane-agents",
            pod_name="p3",
            revision=compute_revision(spec_after),
            transport="websocket",
        )
        await store.complete_session("s-stable", status="completed")

        res = await client.get("/v1/agents/m12-bot/canary", headers=hdrs)
        assert res.status_code == 200
        body = res.json()
        assert body["active"] is True
        assert body["canaryRevision"] == canary_rev_orig
        assert body["stableMetrics"]["totalSessions"] == 1
        assert body["canaryMetrics"]["totalSessions"] == 3
        assert body["canaryMetrics"]["completedSessions"] == 3


# ---------- /v1/sessions cursor + X-Next-Cursor + hardened before= ----------


async def test_list_sessions_cursor_pagination_and_before_hardening(
    gateway_app, asgi_client, login
) -> None:
    # Unicode digits & overflow timestamps must raise HTTP 400 (never 500)
    for bad in ("²:sess1", "9999999999999999999999999:sess1", "abc:sess1", "12345:", ":s1"):
        with pytest.raises(HTTPException) as exc:
            _parse_session_cursor(bad)
        assert exc.value.status_code == 400

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        store = app.state.ctx.sessions
        for i in range(4):
            await store.create_session(
                session_id=f"sess-page-{i}",
                agent_name="bot",
                namespace="voiceplane-agents",
                pod_name=f"pod-{i}",
                revision="r1",
                transport="websocket",
            )

        # Page 1 (limit=2 of 4): returns 2 rows AND emits X-Next-Cursor
        p1 = await client.get("/v1/sessions?limit=2", headers=hdrs)
        assert p1.status_code == 200
        rows1 = p1.json()
        assert len(rows1) == 2
        next_cursor = p1.headers.get("X-Next-Cursor")
        assert next_cursor

        # Page 2 (exact boundary: remaining 2 rows with limit=2): NO X-Next-Cursor!
        p2 = await client.get(f"/v1/sessions?limit=2&cursor={next_cursor}", headers=hdrs)
        assert p2.status_code == 200
        rows2 = p2.json()
        assert len(rows2) == 2
        assert "X-Next-Cursor" not in p2.headers

        # Zero overlap across pages and all 4 sessions returned
        ids1 = [r["sessionId"] for r in rows1]
        ids2 = [r["sessionId"] for r in rows2]
        assert set(ids1).isdisjoint(set(ids2))
        assert set(ids1) | set(ids2) == {f"sess-page-{i}" for i in range(4)}

        # Malformed cursor returns HTTP 400
        bad_cur = await client.get("/v1/sessions?cursor=not-valid-base64!!!", headers=hdrs)
        assert bad_cur.status_code == 400


# ---------- wildcard SCIM token excludes system_admin from list responses ----------


async def test_wildcard_scim_token_excludes_system_admin_from_user_list(
    gateway_app, asgi_client
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        store = app.state.ctx.sessions
        await store.create_scim_user(
            email="sys-idp@example.com",
            name="IdP SysAdmin",
            role="system_admin",
            allowed_namespaces=["*"],
        )
        normal = await store.create_scim_user(
            email="user-idp@example.com",
            name="IdP User",
            role="operator",
            allowed_namespaces=["voiceplane-agents"],
        )
        wild_tok = await store.create_scim_token(name="okta-wild", allowed_namespaces=["*"])

        res = await client.get(
            "/scim/v2/Users",
            headers={"Authorization": f"Bearer {wild_tok.token}"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["totalResults"] == 1
        assert [u["id"] for u in body["Resources"]] == [normal.id]


# ---------- CSRF cookie detection uses the auth parser ----------


def test_malformed_cookie_does_not_hide_session_cookie() -> None:
    from starlette.datastructures import Headers
    from voiceplane_gateway.csrf import CookieOriginCheckMiddleware

    mw = CookieOriginCheckMiddleware(
        None, cookie_names=("__Host-voiceplane_session",), trusted_origins=[]
    )
    raw = 'x=a"b; __Host-voiceplane_session=tok'
    assert mw._carries_session_cookie(Headers({"cookie": raw})) is True
    assert mw._carries_session_cookie(Headers({"cookie": "other=1"})) is False
