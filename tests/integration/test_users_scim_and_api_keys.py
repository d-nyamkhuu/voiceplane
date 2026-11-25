"""User lifecycle: strict SCIM provisioning, API keys that follow their owner, and SSO accounts
that never get a local password."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD


async def _scim_headers(admin: httpx.AsyncClient) -> dict[str, str]:
    r = await admin.post("/v1/admin/scim-tokens", json={"name": "idp"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


async def _idp_user(app, store, email: str, role: str) -> tuple[str, dict[str, str]]:
    """A SAML (IdP-owned) account, which SCIM may manage, plus a session bearer for it."""
    from voiceplane_gateway.auth_service import mint_user_jwt

    user = await store.upsert_federated_user(
        provider="saml",
        email=email,
        name=email.split("@", 1)[0].title(),
        subject=f"nameid-{email}",
        synced_role=role,
        sync_role=True,
        default_namespace="voiceplane-agents",
    )
    token = mint_user_jwt(
        secret=app.state.ctx.settings.jwt_secret,
        user_id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        ttl=600,
    )
    return user.id, {"Authorization": f"Bearer {token}"}


# Post-remediation review 2026-11-24, finding A1.
async def test_scim_entra_string_false_deactivates(hardened_gateway, asgi_client, login) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        bob_id, bob_hdrs = await _idp_user(app, store, "bob@corp.example", "operator")
        async with asgi_client(app) as bob:
            bob.headers.update(bob_hdrs)
            assert (await bob.get("/auth/me")).status_code == 200
            # The exact disable-user payload Entra ID sends for non-gallery apps.
            r = await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "Replace", "path": "active", "value": "False"}],
                },
            )
            assert r.status_code == 200, r.text
            assert r.json()["active"] is False
            assert (await bob.get("/auth/me")).status_code == 401

        # Path-less form with a string value, then re-activation with "True".
        r = await admin.patch(
            f"/scim/v2/Users/{bob_id}",
            headers=scim,
            json={"Operations": [{"op": "replace", "value": {"active": "True"}}]},
        )
        assert r.status_code == 200 and r.json()["active"] is True
        r = await admin.put(
            f"/scim/v2/Users/{bob_id}",
            headers=scim,
            json={"userName": "bob@corp.example", "active": "false"},
        )
        assert r.status_code == 200 and r.json()["active"] is False


# Post-remediation review 2026-11-24, finding A1.
@pytest.mark.parametrize("bad", ["no", "0", 0, 1, None, "", "yes", {"x": 1}])
async def test_scim_rejects_ambiguous_active(bad, hardened_gateway, asgi_client, login) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        r = await admin.post(
            "/scim/v2/Users", headers=scim, json={"userName": "c@corp.example", "active": True}
        )
        assert r.status_code == 201, r.text
        uid = r.json()["id"]
        r = await admin.patch(
            f"/scim/v2/Users/{uid}",
            headers=scim,
            json={"Operations": [{"op": "replace", "path": "active", "value": bad}]},
        )
        assert r.status_code == 400, r.text
        assert r.json()["scimType"] == "invalidValue"
        r = await admin.post(
            "/scim/v2/Users", headers=scim, json={"userName": "d@corp.example", "active": bad}
        )
        assert r.status_code == 400


# Post-remediation review 2026-11-24, finding A2.
async def test_deactivate_and_delete_revoke_owned_keys(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        bob_id, bob_hdrs = await _idp_user(app, store, "bob@corp.example", "admin")
        async with asgi_client(app) as bob:
            bob.headers.update(bob_hdrs)
            r = await bob.post(
                "/v1/api-keys", json={"name": "ci", "keyType": "private", "role": "operator"}
            )
            assert r.status_code == 200, r.text
            assert r.json()["ownerUserId"] == bob_id
            key = r.json()["key"]
            # A key minted with Bob's key is still Bob's.
            r = await bob.post(
                "/v1/api-keys",
                json={"name": "child", "keyType": "public", "role": "operator"},
                headers={"Authorization": f"Bearer {key}"},
            )
            assert r.status_code == 200, r.text
            child = r.json()
            assert child["ownerUserId"] == bob_id

        kh = {"Authorization": f"Bearer {key}"}
        async with asgi_client(app) as anon:
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 200

            r = await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
            )
            assert r.status_code == 200
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 401
            assert (await store.get_api_key(child["id"])).isRevoked

            # Re-activation does not resurrect revoked keys.
            await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={"Operations": [{"op": "replace", "path": "active", "value": True}]},
            )
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 401


# Post-remediation review 2026-11-24, finding A2.
async def test_role_reduction_revokes_keys_and_delete_rejects(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "eve@corp.example",
                "name": "Eve",
                "password": "EvePassword-123456!",
                "role": "admin",
                "allowedNamespaces": ["voiceplane-agents"],
            },
        )
        eve_id = r.json()["id"]
        async with asgi_client(app) as eve:
            await login(eve, "eve@corp.example", "EvePassword-123456!")
            admin_key = (
                await eve.post(
                    "/v1/api-keys", json={"name": "a", "keyType": "private", "role": "admin"}
                )
            ).json()
            viewer_key = (
                await eve.post(
                    "/v1/api-keys", json={"name": "v", "keyType": "private", "role": "viewer"}
                )
            ).json()

        # Demote Eve to operator: the admin-role key exceeds her now and is revoked.
        r = await admin.patch(f"/v1/admin/users/{eve_id}", json={"role": "operator"})
        assert r.status_code == 200
        assert (await store.get_api_key(admin_key["id"])).isRevoked
        assert not (await store.get_api_key(viewer_key["id"])).isRevoked

        # Deleting the user revokes the rest.
        assert (await admin.delete(f"/v1/admin/users/{eve_id}")).status_code == 200
        assert (await store.get_api_key(viewer_key["id"])).isRevoked
        async with asgi_client(app) as anon:
            r = await anon.get(
                "/v1/agents", headers={"Authorization": f"Bearer {viewer_key['key']}"}
            )
            assert r.status_code == 401


# Post-remediation review 2026-11-24, finding A2.
async def test_verify_rejects_key_whose_owner_lost_access_out_of_band(hardened_gateway) -> None:
    """Paths that bypass update_user (e.g. SAML/OAuth role sync) are caught at verification."""
    async with hardened_gateway() as (_app, store):
        user = await store.create_user(
            email="sam@corp.example",
            name="Sam",
            role="admin",
            password="SamPassword-123456!",
            allowed_namespaces=["voiceplane-agents"],
        )
        key = await store.create_api_key(
            name="k",
            key_type="private",
            role="admin",
            allowed_namespaces=["voiceplane-agents"],
            owner_user_id=user.id,
        )
        assert await store.verify_api_key(key.key, ("private",)) is not None
        async with store.session_factory() as db:
            from voiceplane_gateway.db import UserRow

            row = await db.get(UserRow, user.id)
            row.role = "viewer"
            await db.commit()
        assert await store.verify_api_key(key.key, ("private",)) is None
        with pytest.raises(ValueError):
            await store.create_api_key(
                name="too-big",
                key_type="private",
                role="admin",
                allowed_namespaces=["voiceplane-agents"],
                owner_user_id=user.id,
            )


# Post-remediation review 2026-11-24, finding D1.
async def test_admin_cannot_set_password_on_sso_account(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        await admin.post(
            "/v1/admin/users",
            json={
                "email": "ta@corp.example",
                "name": "TA",
                "password": "TenantAdmin-123456!",
                "role": "admin",
                "allowedNamespaces": ["voiceplane-agents"],
            },
        )
        sso = await store.upsert_federated_user(
            provider="saml",
            link_scim=True,
            email="sso@corp.example",
            name="SSO",
            subject="nameid-1",
            default_role="operator",
            default_namespace="voiceplane-agents",
        )
        async with asgi_client(app) as ta:
            await login(ta, "ta@corp.example", "TenantAdmin-123456!")
            r = await ta.patch(
                f"/v1/admin/users/{sso.id}", json={"password": "Chosen-By-Tenant-Admin-1!"}
            )
            assert r.status_code == 400, r.text
            # Other edits still work.
            r = await ta.patch(f"/v1/admin/users/{sso.id}", json={"name": "Renamed"})
            assert r.status_code == 200

        # Even a hash written directly to the row does not enable password login.
        await store.update_user(sso.id, password="Written-Directly-123!")
        async with asgi_client(app) as x:
            r = await x.post(
                "/auth/login",
                json={"email": "sso@corp.example", "password": "Written-Directly-123!"},
            )
            assert r.status_code == 401


async def test_demoting_system_admin_drops_cluster_wide_scope(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "root2@corp.example",
                "name": "Root Two",
                "password": "RootTwoPassword-123!",
                "role": "system_admin",
            },
        )
        assert r.status_code == 200, r.text
        root_id = r.json()["id"]
        assert r.json()["allowedNamespaces"] == ["*"]
        async with asgi_client(app) as root2:
            await login(root2, "root2@corp.example", "RootTwoPassword-123!")
            key = (
                await root2.post(
                    "/v1/api-keys",
                    json={
                        "name": "k",
                        "keyType": "private",
                        "role": "admin",
                        "allowedNamespaces": ["*"],
                    },
                )
            ).json()
            assert key["allowedNamespaces"] == ["*"], key

        r = await admin.patch(f"/v1/admin/users/{root_id}", json={"role": "admin"})
        assert r.status_code == 200, r.text
        assert r.json()["role"] == "admin"
        assert r.json()["allowedNamespaces"] == [app.state.ctx.settings.agents_namespace]
        # The cluster-wide key minted before the demotion no longer fits the owner's scope.
        assert (await store.get_api_key(key["id"])).isRevoked

        # An explicit grant is still honoured (system_admin only).
        r = await admin.patch(
            f"/v1/admin/users/{root_id}", json={"role": "admin", "allowedNamespaces": ["*"]}
        )
        assert r.json()["allowedNamespaces"] == ["*"]


async def test_sso_role_sync_demotion_without_namespace_map_drops_wildcard(
    hardened_gateway,
) -> None:
    async with hardened_gateway() as (_app, store):
        kwargs = {
            "provider": "oauth2",
            "email": "ops@corp.example",
            "name": "Ops",
            "subject": "ops-sub",
            "default_namespace": "voiceplane-agents",
        }
        first = await store.upsert_federated_user(**kwargs, synced_role="system_admin")
        assert first.role == "system_admin" and first.allowedNamespaces == ["*"]
        demoted = await store.upsert_federated_user(
            **kwargs, synced_role="admin", sync_role=True, sync_namespaces=False
        )
        assert demoted.role == "admin"
        assert demoted.allowedNamespaces == ["voiceplane-agents"]


async def test_scim_only_manages_idp_accounts_inside_its_tenants(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        assert (
            await admin.post("/v1/projects", json={"name": "team-b", "namespace": "team-b"})
        ).status_code == 200
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "breakglass@corp.example",
                "name": "Break Glass",
                "password": "BreakGlass-123456!",
                "role": "admin",
                "allowedNamespaces": ["voiceplane-agents"],
            },
        )
        local_id = r.json()["id"]
        r = await admin.post("/v1/admin/scim-tokens", json={"name": "tenant-a idp"})
        assert r.json()["allowedNamespaces"] == ["voiceplane-agents"]
        scim = {"Authorization": f"Bearer {r.json()['token']}"}

        # Local accounts are invisible and immutable to SCIM (no break-glass lockout).
        patch = {"Operations": [{"op": "replace", "path": "active", "value": False}]}
        local_url = f"/scim/v2/Users/{local_id}"
        assert (await admin.patch(local_url, headers=scim, json=patch)).status_code == 403
        assert (await admin.delete(local_url, headers=scim)).status_code == 403
        assert (await admin.get(local_url, headers=scim)).status_code == 404
        listed = (await admin.get("/scim/v2/Users", headers=scim)).json()["Resources"]
        assert all(u["userName"] != "breakglass@corp.example" for u in listed)
        assert all(u["userName"] != HARDENED_ADMIN_EMAIL for u in listed)

        # Entitlements must be registered tenants inside the token's scope.
        for ents, status in (
            ([{"value": "team-b"}], 400),
            ([{"value": "*"}], 400),
            ([{"value": "kube-system"}], 400),
            ([{"value": "never-registered"}], 400),
            ([{"value": "voiceplane-agents"}], 201),
        ):
            user_name = f"u{status}{len(ents[0]['value'])}@corp.example"
            r = await admin.post(
                "/scim/v2/Users",
                headers=scim,
                json={"userName": user_name, "entitlements": ents},
            )
            assert r.status_code == status, (ents, r.text)
        assert (
            await admin.post("/scim/v2/Users", headers=scim, json={"userName": "not-an-email@"})
        ).status_code == 400

        # A user in another tenant is out of this token's reach.
        other_id, _ = await _idp_user(app, store, "carol@corp.example", "viewer")
        await store.update_user(other_id, allowed_namespaces=["team-b"])
        other_url = f"/scim/v2/Users/{other_id}"
        assert (await admin.get(other_url, headers=scim)).status_code == 404
        assert (await admin.patch(other_url, headers=scim, json=patch)).status_code == 404

        # Tokens can be scoped to several tenants, or explicitly cluster-wide.
        r = await admin.post(
            "/v1/admin/scim-tokens", json={"name": "all", "allowedNamespaces": ["*"]}
        )
        wide = {"Authorization": f"Bearer {r.json()['token']}"}
        assert (await admin.get(other_url, headers=wide)).status_code == 200
        r = await admin.post(
            "/v1/admin/scim-tokens", json={"name": "bad", "allowedNamespaces": ["kube-system"]}
        )
        assert r.status_code == 403


async def test_scim_patch_applies_entra_paths_or_rejects_them(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        uid, _ = await _idp_user(app, store, "ada@corp.example", "operator")

        async def patch(*ops: dict) -> httpx.Response:
            return await admin.patch(
                f"/scim/v2/Users/{uid}", headers=scim, json={"Operations": list(ops)}
            )

        r = await patch(
            {
                "op": "Replace",
                "path": 'emails[type eq "work"].value',
                "value": "ada.l@corp.example",
            },
            {"op": "Replace", "path": 'roles[primary eq "True"].value', "value": "admin"},
            {"op": "Add", "path": "name.givenName", "value": "Ada"},
            {"op": "Add", "path": "name.familyName", "value": "Lovelace"},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["userName"] == "ada.l@corp.example"
        assert body["roles"][0]["value"] == "admin"
        assert body["displayName"] == "Ada Lovelace"

        # remove roles falls back to the default role, so the IdP can actually downgrade.
        r = await patch({"op": "remove", "path": "roles"})
        assert r.status_code == 200 and r.json()["roles"][0]["value"] == "viewer"

        for bad_op, scim_type in (
            ({"op": "replace", "path": "title", "value": "CEO"}, "invalidPath"),
            ({"path": "active", "value": False}, "invalidSyntax"),
            ({"op": "merge", "path": "active", "value": False}, "invalidSyntax"),
            ({"op": "replace", "path": "roles", "value": "root"}, "invalidValue"),
            ({"op": "remove", "path": "userName"}, "mutability"),
            ({"op": "replace", "value": {"nickName": "x"}}, "invalidPath"),
        ):
            r = await patch(bad_op)
            assert r.status_code == 400, (bad_op, r.text)
            assert r.json()["scimType"] == scim_type, (bad_op, r.json())
        # Nothing from the rejected operations was applied.
        r = await admin.get(f"/scim/v2/Users/{uid}", headers=scim)
        assert r.json()["active"] is True and r.json()["roles"][0]["value"] == "viewer"

        # RFC 7644 §3.4.2.4: out-of-range paging values are clamped, not 422.
        r = await admin.get("/scim/v2/Users?startIndex=0&count=500", headers=scim)
        assert r.status_code == 200 and r.json()["startIndex"] == 1


# UI e2e finding: "Disable" promised to invalidate active sessions, but re-enabling the account
# brought every old cookie back, because only the per-request is_active check stopped them.
async def test_disabling_a_user_ends_their_sessions_for_good(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "carol@corp.example",
                "name": "Carol",
                "password": "Carol-Passw0rd-1!",
                "role": "operator",
            },
        )
        assert r.status_code == 200, r.text
        carol_id = r.json()["id"]
        async with asgi_client(app) as carol:
            old = await login(carol, "carol@corp.example", "Carol-Passw0rd-1!")
            assert (await carol.get("/auth/me")).status_code == 200

            r = await admin.patch(f"/v1/admin/users/{carol_id}", json={"isActive": False})
            assert r.status_code == 200 and r.json()["isActive"] is False
            assert (await carol.get("/auth/me")).status_code == 401
            r = await admin.patch(f"/v1/admin/users/{carol_id}", json={"isActive": True})
            assert r.status_code == 200 and r.json()["isActive"] is True

            # The pre-disable session (cookie or bearer) stays dead after re-enabling...
            assert (await carol.get("/auth/me")).status_code == 401
            async with asgi_client(app) as thief:
                assert (await thief.get("/auth/me", headers=old)).status_code == 401

        # ...while a fresh sign-in works again (a later second than the cut-off).
        await asyncio.sleep(1.05)
        async with asgi_client(app) as carol:
            await login(carol, "carol@corp.example", "Carol-Passw0rd-1!")
            assert (await carol.get("/auth/me")).status_code == 200

        # SCIM deprovisioning (active=false) cuts sessions the same way.
        bob_id, bob_hdrs = await _idp_user(app, store, "bob@corp.example", "operator")
        scim = await _scim_headers(admin)
        for active in (False, True):
            r = await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={"Operations": [{"op": "replace", "path": "active", "value": active}]},
            )
            assert r.status_code == 200, r.text
        async with asgi_client(app) as bob:
            assert (await bob.get("/auth/me", headers=bob_hdrs)).status_code == 401
