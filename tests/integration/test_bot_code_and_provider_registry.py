"""Tests for direct bot.py ConfigMap deploy/GC and the extensible Pipecat provider registry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from voiceplane_common.crd import VoiceAgentSpec, compute_revision
from voiceplane_gateway.provider_registry import load_provider_catalog
from voiceplane_operator.pod_builder import build_agent_pod_manifest


@pytest.fixture
def gateway_settings(tmp_path: Path) -> dict[str, Any]:
    return dict(
        auth_mode="enforced",
        jwt_secret="botcode-test-secret-32-chars-minimum",
        admin_email="sys@test.local",
        admin_password="sys-password",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )


async def test_bot_code_validation_rolling_revision_and_delete_cleanup(
    client, k8s, admin_headers
) -> None:
    hdr = admin_headers

    # 1. Invalid Python syntax is rejected with 400
    bad_syntax = await client.post(
        "/v1/agents",
        headers=hdr,
        json={
            "name": "inline-bot",
            "namespace": "voiceplane-agents",
            "spec": {"image": "voiceplane/runner-base:dev"},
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
            "namespace": "voiceplane-agents",
            "spec": {"image": "voiceplane/runner-base:dev"},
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
            "namespace": "voiceplane-agents",
            "spec": {"image": "voiceplane/runner-base:dev"},
            "botCode": code_v1,
        },
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["spec"]["codeConfigMap"] == "voiceplane-code-inline-bot"
    assert body1["spec"]["codeSha256"]
    cm_owner = k8s.configmap_owners[("voiceplane-agents", "voiceplane-code-inline-bot")]
    assert cm_owner == "uid-voiceplane-agents-inline-bot"

    # 4. GET /v1/agents/{name}/code returns the stored code
    got_code = await client.get(
        "/v1/agents/inline-bot/code?namespace=voiceplane-agents", headers=hdr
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
            "namespace": "voiceplane-agents",
            "spec": {"image": "voiceplane/runner-base:dev"},
            "botCode": code_v2,
        },
    )
    assert r2.status_code == 200
    assert r2.json()["revision"] != body1["revision"]

    # 6. Deleting the agent deletes its managed ConfigMap too!
    deleted = await client.delete("/v1/agents/inline-bot?namespace=voiceplane-agents", headers=hdr)
    assert deleted.status_code == 200
    assert ("voiceplane-agents", "voiceplane-code-inline-bot") not in k8s.configmaps

    # 7. Switching from code mode back to custom image via clearBotCode cleans ConfigMap
    await client.post(
        "/v1/agents",
        headers=hdr,
        json={
            "name": "switch-bot",
            "namespace": "voiceplane-agents",
            "spec": {"image": "voiceplane/runner-base:dev"},
            "botCode": code_v1,
        },
    )
    assert ("voiceplane-agents", "voiceplane-code-switch-bot") in k8s.configmaps
    switched = await client.post(
        "/v1/agents",
        headers=hdr,
        json={
            "name": "switch-bot",
            "namespace": "voiceplane-agents",
            "spec": {"image": "repo/custom-bot:v2"},
            "clearBotCode": True,
        },
    )
    assert switched.status_code == 200
    assert switched.json()["spec"]["codeConfigMap"] is None
    assert ("voiceplane-agents", "voiceplane-code-switch-bot") not in k8s.configmaps


def test_pod_builder_mounts_code_configmap_read_only() -> None:
    spec = VoiceAgentSpec(
        image="voiceplane/runner-base:dev",
        codeConfigMap="voiceplane-code-my-bot",
        codeSha256="abcdef1234",
    )
    pod = build_agent_pod_manifest(
        agent_name="my-bot",
        namespace="voiceplane-agents",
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
        },
        {
            "name": "tmp",
            "mountPath": "/tmp",
        },
    ]
    vols = pod["spec"]["volumes"]
    assert vols == [
        {
            "name": "bot-code",
            "configMap": {"name": "voiceplane-code-my-bot", "defaultMode": 0o444},
        },
        {
            "name": "tmp",
            "emptyDir": {"sizeLimit": "512Mi"},
        },
    ]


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
