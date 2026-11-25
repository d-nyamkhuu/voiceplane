"""User lifecycle: strict SCIM provisioning, API keys that follow their owner, and SSO accounts
that never get a local password."""

from __future__ import annotations

import httpx
import pytest
from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD


async def _scim_headers(admin: httpx.AsyncClient) -> dict[str, str]:
    r = await admin.post("/v1/admin/scim-tokens", json={"name": "idp"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# Post-remediation review 2026-11-24, finding A1.
async def test_scim_entra_string_false_deactivates(hardened_gateway, asgi_client, login) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "bob@corp.example",
                "name": "Bob",
                "password": "BobPassword-123456!",
                "role": "operator",
                "allowedNamespaces": ["voiceplane-agents"],
            },
        )
        bob_id = r.json()["id"]
        async with asgi_client(app) as bob:
            await login(bob, "bob@corp.example", "BobPassword-123456!")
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
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "bob@corp.example",
                "name": "Bob",
                "password": "BobPassword-123456!",
                "role": "admin",
                "allowedNamespaces": ["voiceplane-agents"],
            },
        )
        bob_id = r.json()["id"]
        async with asgi_client(app) as bob:
            await login(bob, "bob@corp.example", "BobPassword-123456!")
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
