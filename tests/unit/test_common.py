"""Unit tests for voiceplane_common: CRD models and schema, revision hashing, profiles, auth."""

from __future__ import annotations

import pytest
import yaml
from helm_render import CHART_DIR
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.auth import (
    mint_session_token,
    verify_bearer_token,
    verify_session_token,
)
from voiceplane_common.crd import (
    CanarySpec,
    EnvVarSpec,
    ScalingSpec,
    TransportsSpec,
    VoiceAgentSpec,
    build_canary_pod_spec,
    compute_revision,
)
from voiceplane_common.k8s import ignore_404
from voiceplane_common.profiles import resolve_resources


def test_scaling_bounds_validation() -> None:
    with pytest.raises(ValueError, match="minAgents cannot exceed maxAgents"):
        ScalingSpec(minAgents=5, maxAgents=2)


def test_revision_hash_ignores_scaling_but_tracks_template_changes() -> None:
    spec_a = VoiceAgentSpec(
        image="repo/bot:v1",
        scaling=ScalingSpec(minAgents=1, maxAgents=5),
    )
    spec_b = VoiceAgentSpec(
        image="repo/bot:v1",
        scaling=ScalingSpec(minAgents=4, maxAgents=20),
    )
    spec_c = VoiceAgentSpec(
        image="repo/bot:v2",
        scaling=ScalingSpec(minAgents=1, maxAgents=5),
    )
    spec_d = VoiceAgentSpec(
        image="repo/bot:v1",
        env=[EnvVarSpec(name="FOO", value="bar")],
    )

    assert compute_revision(spec_a) == compute_revision(spec_b)
    assert compute_revision(spec_a) != compute_revision(spec_c)
    assert compute_revision(spec_a) != compute_revision(spec_d)
    # Pinned: a changed hash rolls every agent's pods on upgrade. Stored specs carry the
    # imagePullPolicy they were created with ("Always" was the default before it became optional).
    assert compute_revision(VoiceAgentSpec(image="r/b:v1", imagePullPolicy="Always")) == (
        "e6db97f75d"
    )


def test_canary_pod_spec_override_rules() -> None:
    stable = VoiceAgentSpec(
        image="repo/bot:v1",
        imagePullPolicy="Never",
        agentProfile="agent-2x",
        secretRefs=["keys"],
        env=[EnvVarSpec(name="A", value="1")],
        command=["python"],
        codeConfigMap="voiceplane-code-bot",
        codeSha256="abc",
    )
    unset = build_canary_pod_spec(
        stable.model_copy(
            update={"canary": CanarySpec(revision="c1", image="repo/bot:v2", agentProfile="")}
        )
    )
    assert unset.image == "repo/bot:v2"
    assert unset.imagePullPolicy == "Never" and unset.agentProfile == "agent-2x"
    assert unset.secretRefs == ["keys"] and unset.env == stable.env
    assert unset.command == ["python"]
    # The canary never inherits the stable bot code.
    assert unset.codeConfigMap is None and unset.codeSha256 is None
    assert unset.canary is None

    emptied = build_canary_pod_spec(
        stable.model_copy(
            update={
                "canary": CanarySpec(
                    revision="c1", image="repo/bot:v2", secretRefs=[], env=[], command=[]
                )
            }
        )
    )
    assert emptied.secretRefs == [] and emptied.env == [] and emptied.command == []


def test_ignore_404_swallows_only_not_found() -> None:
    with ignore_404():
        raise ApiException(status=404)
    with pytest.raises(ApiException), ignore_404():
        raise ApiException(status=500)


def test_compute_profiles_and_custom_gpu_override() -> None:
    res_1x = resolve_resources("agent-1x")
    assert res_1x["requests"]["cpu"] == "500m"
    assert res_1x["requests"]["memory"] == "1Gi"

    res_gpu = resolve_resources("agent-2x", {"cpu": "4", "memory": "16Gi", "gpu": "1"})
    assert res_gpu["requests"]["cpu"] == "4"
    assert res_gpu["limits"]["memory"] == "16Gi"
    assert res_gpu["limits"]["nvidia.com/gpu"] == "1"


def test_bearer_and_hmac_session_tokens() -> None:
    assert verify_bearer_token("Bearer secret-1", ["secret-1", "secret-2"])
    assert not verify_bearer_token("Bearer wrong", ["secret-1"])
    assert not verify_bearer_token(None, [])  # fail-closed when no keys configured

    token = mint_session_token("my-hmac-key", "sess-123", "voice-agent", ttl_seconds=60)
    payload = verify_session_token("my-hmac-key", token)
    assert payload is not None
    assert payload["sid"] == "sess-123"
    assert payload["ag"] == "voice-agent"

    assert verify_session_token("wrong-key", token) is None

    expired = mint_session_token("my-hmac-key", "sess-123", "voice-agent", ttl_seconds=-5)
    assert verify_session_token("my-hmac-key", expired) is None


def test_crd_includes_cel_scaling_validation() -> None:
    crd = yaml.safe_load((CHART_DIR / "crds" / "voiceagent-crd.yaml").read_text())
    spec_props = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"][
        "properties"
    ]
    validations = spec_props["scaling"]["x-kubernetes-validations"]
    assert any("self.maxAgents >= self.minAgents" in v["rule"] for v in validations)
    assert spec_props["runnerPort"]["maximum"] == 65535


# Post-remediation review 2026-11-24, finding E6.
def test_unlisted_resource_names_are_dropped() -> None:
    from voiceplane_common.profiles import resolve_resources

    res = resolve_resources(
        "agent-1x",
        {
            "limits": {"amd.com/gpu": "8", "hugepages-2Mi": "1Gi", "ephemeral-storage": "2Gi"},
            "requests": {"example.com/fpga": "1"},
        },
    )
    assert "amd.com/gpu" not in res["limits"] and "hugepages-2Mi" not in res["limits"]
    assert "example.com/fpga" not in res["requests"]
    assert res["limits"]["ephemeral-storage"] == "2Gi"


@pytest.mark.parametrize(
    "target",
    [
        "+18005551212",
        "tel:+442071234567",
        "2000",
        "sip:2000@asterisk.test-deps.svc.cluster.local",
        "sips:support@pbx.example.com:5061;transport=tls",
    ],
)
def test_transfer_target_accepts_dialable_destinations(target: str) -> None:
    from voiceplane_common.models import SessionTransferRequest

    assert SessionTransferRequest(transferTo=f"  {target} ").transferTo == target


@pytest.mark.parametrize(
    "target",
    [
        "http://evil.example/",
        "+0123",
        "tel:18005551212",
        "sip:@host",
        "sip:a@b\r\nX-Injected: 1",
        "+1800555121212345678",
        "call me maybe",
    ],
)
def test_transfer_target_rejects_non_dialable_strings(target: str) -> None:
    from pydantic import ValidationError
    from voiceplane_common.models import SessionTransferRequest

    with pytest.raises(ValidationError):
        SessionTransferRequest(transferTo=target)


def test_transfer_allowlist_matches_exact_and_prefix_only() -> None:
    from voiceplane_gateway.routes.public import transfer_target_allowed

    allow = ["+1800555*", "sip:2000@pbx.local", "*", " "]
    assert transfer_target_allowed("+18005551234", allow)
    assert transfer_target_allowed("sip:2000@pbx.local", allow)
    assert not transfer_target_allowed("sip:2000@pbx.local.evil", allow[:2])
    assert not transfer_target_allowed("+19005551234", allow[:2])
    # A bare "*" is not a wildcard for everything: the prefix must be non-empty.
    assert not transfer_target_allowed("+19005551234", ["*"])
    assert not transfer_target_allowed("+18005551234", [])


def test_agent_transfer_allowlist_is_validated_on_the_spec() -> None:
    spec = TransportsSpec(transferAllowlist=[" +1800555* ", "", "sip:2000@pbx.local", "+1800555*"])
    assert spec.transferAllowlist == ["+1800555*", "sip:2000@pbx.local"]
    for bad in (["*"], ["http://evil.example"], ["+1 800*"], ["+0123"]):
        with pytest.raises(ValueError):
            TransportsSpec(transferAllowlist=bad)
