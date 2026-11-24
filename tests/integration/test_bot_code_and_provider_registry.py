"""Tests for direct bot.py ConfigMap deploy/GC and the extensible Pipecat provider registry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.provider_registry import load_provider_catalog
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest


class _CodeMemK8s:
    connected = True

    def __init__(self) -> None:
        self.agents: dict[tuple[str, str], AgentResponse] = {}
        self.uids: dict[tuple[str, str], str] = {}
        self.configmaps: dict[tuple[str, str], dict[str, Any]] = {}

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        return [a for (ns, _), a in self.agents.items() if namespace in (None, "*", ns)]

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get((namespace or "pipecat-agents", name))

    async def get_agent_uid(self, name: str, namespace: str | None = None) -> str | None:
        return self.uids.get((namespace or "pipecat-agents", name))

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        ns = namespace or "pipecat-agents"
        key = (ns, name)
        self.uids.setdefault(key, f"uid-{ns}-{name}")
        resp = AgentResponse(
            name=name,
            namespace=ns,
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(),
        )
        self.agents[key] = resp
        return resp

    async def delete_agent(self, name: str, namespace: str | None = None) -> bool:
        ns = namespace or "pipecat-agents"
        existed = self.agents.pop((ns, name), None) is not None
        self.uids.pop((ns, name), None)
        if existed:
            await self.delete_agent_code_configmap(name, namespace=ns)
        return existed

    async def upsert_agent_code_configmap(
        self,
        agent_name: str,
        code: str,
        namespace: str | None = None,
        owner_uid: str | None = None,
    ) -> str:
        ns = namespace or "pipecat-agents"
        cm_name = f"pipecat-code-{agent_name}"[:63].rstrip("-")
        self.configmaps[(ns, cm_name)] = {"code": code, "owner_uid": owner_uid}
        return cm_name

    async def attach_code_configmap_owner(
        self, agent_name: str, owner_uid: str, namespace: str | None = None
    ) -> None:
        ns = namespace or "pipecat-agents"
        cm_name = f"pipecat-code-{agent_name}"[:63].rstrip("-")
        if (ns, cm_name) in self.configmaps:
            self.configmaps[(ns, cm_name)]["owner_uid"] = owner_uid

    async def get_agent_code(
        self, agent_name: str, namespace: str | None = None
    ) -> tuple[str, str] | None:
        ns = namespace or "pipecat-agents"
        cm_name = f"pipecat-code-{agent_name}"[:63].rstrip("-")
        entry = self.configmaps.get((ns, cm_name))
        if not entry:
            return None
        return cm_name, str(entry["code"])

    async def delete_agent_code_configmap(
        self, agent_name: str, namespace: str | None = None
    ) -> bool:
        ns = namespace or "pipecat-agents"
        cm_name = f"pipecat-code-{agent_name}"[:63].rstrip("-")
        return self.configmaps.pop((ns, cm_name), None) is not None

    async def list_secrets(self, namespace: str | None = None) -> list[Any]:
        return []

    async def list_pods(
        self, agent_name: str | None = None, namespace: str | None = None
    ) -> list[Any]:
        return []


@pytest.mark.asyncio
async def test_bot_code_validation_rolling_revision_and_delete_cleanup(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _CodeMemK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'botcode.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="botcode-test-secret-32-chars-minimum",
        admin_email="sys@test.local",
        admin_password="sys-password",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings,
        redis_client=redis,
        k8s_client=k8s,  # type: ignore[arg-type]
        session_store=store,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/auth/login", json={"email": "sys@test.local", "password": "sys-password"}
            )
            hdr = {"Authorization": f"Bearer {login.cookies["__Host-pipecat_session"]}"}

            # 1. Invalid Python syntax is rejected with 400
            bad_syntax = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "inline-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "pipecat-k8s/runner-base:dev"},
                    "botCode": "async def bot(:\n    pass\n",
                },
            )
            assert bad_syntax.status_code == 400
            assert "syntax" in bad_syntax.text.lower()

            # 2. Oversized code (> 256 KiB) is rejected with 400
            too_big = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "inline-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "pipecat-k8s/runner-base:dev"},
                    "botCode": "# " + ("x" * 270_000),
                },
            )
            assert too_big.status_code == 400

            # 3. Valid bot.py creates ConfigMap, sets ownerReference, and computes revision
            code_v1 = "async def bot(args):\n    await args.cancel_event.wait()\n"
            r1 = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "inline-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "pipecat-k8s/runner-base:dev"},
                    "botCode": code_v1,
                },
            )
            assert r1.status_code == 200
            body1 = r1.json()
            assert body1["spec"]["codeConfigMap"] == "pipecat-code-inline-bot"
            assert body1["spec"]["codeSha256"]
            cm_entry = k8s.configmaps[("pipecat-agents", "pipecat-code-inline-bot")]
            assert cm_entry["owner_uid"] == "uid-pipecat-agents-inline-bot"

            # 4. GET /v1/agents/{name}/code returns the stored code
            got_code = await client.get(
                "/v1/agents/inline-bot/code?namespace=pipecat-agents", headers=hdr
            )
            assert got_code.status_code == 200
            assert got_code.json()["code"] == code_v1

            # 5. Editing bot.py changes revision hash (triggering zero-downtime rolling update)
            code_v2 = "async def bot(args):\n    # v2\n    await args.cancel_event.wait()\n"
            r2 = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "inline-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "pipecat-k8s/runner-base:dev"},
                    "botCode": code_v2,
                },
            )
            assert r2.status_code == 200
            assert r2.json()["revision"] != body1["revision"]

            # 6. Deleting the agent deletes its managed ConfigMap too!
            deleted = await client.delete(
                "/v1/agents/inline-bot?namespace=pipecat-agents", headers=hdr
            )
            assert deleted.status_code == 200
            assert ("pipecat-agents", "pipecat-code-inline-bot") not in k8s.configmaps

            # 7. Switching from code mode back to custom image via clearBotCode cleans ConfigMap
            await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "switch-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "pipecat-k8s/runner-base:dev"},
                    "botCode": code_v1,
                },
            )
            assert ("pipecat-agents", "pipecat-code-switch-bot") in k8s.configmaps
            switched = await client.post(
                "/v1/agents",
                headers=hdr,
                json={
                    "name": "switch-bot",
                    "namespace": "pipecat-agents",
                    "spec": {"image": "repo/custom-bot:v2"},
                    "clearBotCode": True,
                },
            )
            assert switched.status_code == 200
            assert switched.json()["spec"]["codeConfigMap"] is None
            assert ("pipecat-agents", "pipecat-code-switch-bot") not in k8s.configmaps

    await redis.aclose()
    await store.close()


def test_pod_builder_mounts_code_configmap_read_only() -> None:
    spec = PipecatAgentSpec(
        image="pipecat-k8s/runner-base:dev",
        codeConfigMap="pipecat-code-my-bot",
        codeSha256="abcdef1234",
    )
    pod = build_agent_pod_manifest(
        agent_name="my-bot",
        namespace="pipecat-agents",
        revision=compute_revision(spec),
        spec=spec,
    )
    mounts = pod["spec"]["containers"][0]["volumeMounts"]
    assert mounts == [
        {
            "name": "bot-code",
            "mountPath": "/app/bot.py",
            "subPath": "bot.py",
            "readOnly": True,
        }
    ]
    vols = pod["spec"]["volumes"]
    assert vols == [
        {
            "name": "bot-code",
            "configMap": {"name": "pipecat-code-my-bot", "defaultMode": 0o444},
        }
    ]


@pytest.mark.asyncio
async def test_provider_catalog_comprehensive_and_runtime_extensible(tmp_path: Path) -> None:
    catalog = load_provider_catalog()
    ids = {p["id"] for p in catalog}
    categories = {p["category"] for p in catalog}
    assert len(catalog) >= 65
    assert {"llm", "realtime", "stt", "tts", "avatar", "transport"} <= categories
    for required_id in (
        "openai",
        "gemini",
        "anthropic",
        "azure-openai",
        "aws-bedrock",
        "openai-realtime",
        "gemini-live",
        "deepgram",
        "deepgram-tts",
        "cartesia",
        "elevenlabs",
        "rime",
        "speechmatics",
        "soniox",
        "heygen",
        "tavus",
        "telnyx",
        "plivo",
    ):
        assert required_id in ids

    # Runtime extraProviders JSON injects brand-new provider without code changes
    custom_json = json.dumps(
        [
            {
                "id": "acme-internal-llm",
                "name": "Acme Internal LLM",
                "category": "llm",
                "defaultBaseUrl": "https://llm.acme.internal/v1",
                "baseUrlEnvVar": "ACME_LLM_URL",
                "supportsModelDiscovery": True,
                "secretFields": [{"envVar": "ACME_LLM_KEY", "label": "Acme Key"}],
                "configFields": [
                    {
                        "envVar": "ACME_LLM_MODEL",
                        "label": "Model",
                        "default": "acme-v1",
                        "kind": "model",
                    }
                ],
            }
        ]
    )
    extended = load_provider_catalog(extra_json=custom_json)
    acme = next(p for p in extended if p["id"] == "acme-internal-llm")
    assert acme["discoveryProtocol"] == "openai"
    assert acme["customExtension"] is True
