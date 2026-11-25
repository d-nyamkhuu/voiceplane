"""Unit tests for LiveKit JWT minting, telephony handshake routing, and CLI TOML config."""

from __future__ import annotations

from pathlib import Path

import jwt
from voiceplane_cli.config import load_deploy_toml, to_crd_manifest
from voiceplane_common.crd import VoiceAgentSpec
from voiceplane_gateway.transports.livekit import mint_livekit_token
from voiceplane_gateway.transports.websocket import extract_agent_from_telephony_frame


def test_livekit_jwt_claims() -> None:
    secret = "super-secret-livekit-key-32-chars-minimum"
    token = mint_livekit_token(
        api_key="mykey",
        api_secret=secret,
        identity="agent-1",
        room_name="room-abc",
        room_create=True,
    )
    decoded = jwt.decode(token, secret, algorithms=["HS256"])
    assert decoded["iss"] == "mykey"
    assert decoded["sub"] == "agent-1"
    assert decoded["video"]["room"] == "room-abc"
    assert decoded["video"]["roomJoin"] is True
    assert decoded["video"]["roomCreate"] is True


def test_twilio_handshake_extracts_agent_from_pipecat_cloud_service_host() -> None:
    frame = {
        "event": "start",
        "streamSid": "MZ123",
        "start": {
            "callSid": "CA456",
            "customParameters": {"_pipecatCloudServiceHost": "support-bot.acme-org"},
        },
    }
    agent, call_data = extract_agent_from_telephony_frame("twilio", frame)
    assert agent == "support-bot"
    assert call_data["streamSid"] == "MZ123"
    assert call_data["callSid"] == "CA456"


def test_voiceplane_toml_parsing_and_crd_export(tmp_path: Path) -> None:
    toml_file = tmp_path / "voiceplane.toml"
    toml_file.write_text(
        """
agent_name = "sales-voice"
image = "ghcr.io/acme/sales-voice:v3"
secret_sets = ["sales-secrets", "shared-llm"]
image_pull_secrets = ["ghcr-creds"]
agent_profile = "agent-2x"

[scaling]
min_agents = 3
max_agents = 25
reuse_policy = "Cooldown"

[transports]
default = "livekit"
""",
        encoding="utf-8",
    )
    name, spec = load_deploy_toml(toml_file)
    assert name == "sales-voice"
    assert spec.image == "ghcr.io/acme/sales-voice:v3"
    assert spec.secretRefs == ["sales-secrets", "shared-llm"]
    assert spec.imagePullSecrets == ["ghcr-creds"]
    assert spec.scaling.minAgents == 3
    assert spec.scaling.maxAgents == 25

    crd = to_crd_manifest(name, spec)
    assert crd["kind"] == "VoiceAgent"
    assert crd["apiVersion"] == "voiceplane.io/v1alpha1"
    assert crd["metadata"]["name"] == "sales-voice"
    assert crd["spec"]["agentProfile"] == "agent-2x"


def test_voiceplane_toml_single_string_secret_convenience(tmp_path: Path) -> None:
    toml_file = tmp_path / "voiceplane.toml"
    toml_file.write_text(
        'agent_name = "a"\nimage = "ghcr.io/acme/a:v1"\n'
        'secret_sets = "one-secret"\nimage_pull_secrets = "one-pull"\n',
        encoding="utf-8",
    )
    _, spec = load_deploy_toml(toml_file)
    assert spec.secretRefs == ["one-secret"]
    assert spec.imagePullSecrets == ["one-pull"]


def test_voiceplane_toml_image_pull_policy_uses_model_default_unless_set(tmp_path: Path) -> None:
    toml_file = tmp_path / "voiceplane.toml"
    toml_file.write_text('agent_name = "a"\nimage = "ghcr.io/acme/a:v1"\n', encoding="utf-8")
    _, spec = load_deploy_toml(toml_file)
    assert spec.imagePullPolicy == VoiceAgentSpec.model_fields["imagePullPolicy"].default

    toml_file.write_text(
        'agent_name = "a"\nimage = "ghcr.io/acme/a:v1"\nimage_pull_policy = "IfNotPresent"\n',
        encoding="utf-8",
    )
    _, spec = load_deploy_toml(toml_file)
    assert spec.imagePullPolicy == "IfNotPresent"
