"""Agent pod manifest builder: restricted security context, per-pod derived keys, env and
ServiceAccount rules, air-gapped registries; and the operator refusing reserved namespaces."""

from __future__ import annotations

import pytest
from voiceplane_common.auth import runner_callback_key, runner_command_key
from voiceplane_common.crd import EnvVarSpec, VoiceAgentSpec
from voiceplane_operator.main import reconcile_agent
from voiceplane_operator.pod_builder import build_agent_pod_manifest, rewrite_image_registry


def test_agent_pod_builder_sets_run_as_non_root() -> None:
    pod = build_agent_pod_manifest(
        agent_name="voice-bot",
        namespace="voiceplane-agents",
        revision="abc12345",
        spec=VoiceAgentSpec(image="repo/bot:v1"),
    )
    assert pod["spec"]["securityContext"]["runAsNonRoot"] is True
    assert pod["spec"]["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    container_sc = pod["spec"]["containers"][0]["securityContext"]
    assert container_sc["allowPrivilegeEscalation"] is False
    assert container_sc["capabilities"]["drop"] == ["ALL"]


@pytest.mark.parametrize(
    ("spec_policy", "force", "expected"),
    [
        (None, True, "Always"),
        ("Never", True, "Always"),
        ("IfNotPresent", True, "Always"),
        (None, False, "IfNotPresent"),
        ("Always", False, "Always"),
        ("Never", False, "Never"),
    ],
)
def test_pod_builder_resolves_image_pull_policy(spec_policy, force, expected) -> None:
    """forceImagePullAlways wins; otherwise the spec's policy, and IfNotPresent when unset."""
    pod = build_agent_pod_manifest(
        agent_name="voice-bot",
        namespace="voiceplane-agents",
        revision="abc12345",
        spec=VoiceAgentSpec(image="repo/bot:v1", imagePullPolicy=spec_policy),
        force_image_pull_always=force,
    )
    assert pod["spec"]["containers"][0]["imagePullPolicy"] == expected


def test_pod_builder_injects_only_derived_pod_keys() -> None:
    manifest = build_agent_pod_manifest(
        agent_name="voice",
        namespace="voiceplane-agents",
        revision="abc1234567",
        spec=VoiceAgentSpec(image="repo/bot:v1"),
        internal_auth_secret="hmac-top-secret",
    )
    env_map = {e["name"]: e.get("value") for e in manifest["spec"]["containers"][0]["env"]}
    assert "hmac-top-secret" not in env_map.values()
    assert env_map["VOICEPLANE_RUNNER_COMMAND_KEY"]
    assert env_map["VOICEPLANE_RUNNER_CALLBACK_KEY"]
    assert env_map["VOICEPLANE_RUNNER_COMMAND_KEY"] != env_map["VOICEPLANE_RUNNER_CALLBACK_KEY"]


# Security remediation, finding C-2.
async def test_pod_builder_and_reserved_namespaces() -> None:
    spec = VoiceAgentSpec(
        image="repo/bot:v1",
        serviceAccountName="voiceplane-controller",
        env=[
            EnvVarSpec(name="VOICEPLANE_INTERNAL_AUTH_SECRET", value="overridden"),
            EnvVarSpec(name="POD_NAMESPACE", value="kube-system"),
            EnvVarSpec(name="MY_APP_VAR", value="safe"),
        ],
    )
    # L13: custom ServiceAccounts are rejected unless explicitly allowlisted
    with pytest.raises(ValueError, match="allowlist"):
        build_agent_pod_manifest(
            agent_name="voice",
            namespace="voiceplane-agents",
            revision="rev1234567",
            spec=spec,
            internal_auth_secret="real-secret",
        )
    manifest = build_agent_pod_manifest(
        agent_name="voice",
        namespace="voiceplane-agents",
        revision="rev1234567",
        spec=spec.model_copy(update={"serviceAccountName": None}),
        internal_auth_secret="real-secret",
    )
    pod_spec = manifest["spec"]
    pod_name = manifest["metadata"]["name"]
    assert pod_spec["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod_spec
    env_map = {e["name"]: e.get("value") for e in pod_spec["containers"][0]["env"]}
    # C1: the master secret never reaches the pod (and tenants can't inject it either);
    # only keys derived for this exact pod are present.
    assert "VOICEPLANE_INTERNAL_AUTH_SECRET" not in env_map
    assert "real-secret" not in env_map.values()
    assert env_map["VOICEPLANE_RUNNER_COMMAND_KEY"] == runner_command_key(
        "real-secret", "voiceplane-agents", pod_name
    )
    assert env_map["VOICEPLANE_RUNNER_CALLBACK_KEY"] == runner_callback_key(
        "real-secret", "voiceplane-agents", pod_name
    )
    assert env_map["MY_APP_VAR"] == "safe"
    allowed = build_agent_pod_manifest(
        agent_name="voice",
        namespace="voiceplane-agents",
        revision="rev1234567",
        spec=spec,
        internal_auth_secret="real-secret",
        allowed_service_accounts=frozenset({"voiceplane-controller"}),
    )
    assert allowed["spec"]["serviceAccountName"] == "voiceplane-controller"

    # Operator refuses reconciling VoiceAgent in reserved control-plane namespaces
    res = await reconcile_agent(
        name="evil", namespace="voiceplane-system", spec_dict={"image": "repo/evil:v1"}
    )
    assert res is not None and res["phase"] == "Rejected"


def test_air_gapped_image_registry_rewriting() -> None:
    reg = "registry.internal.corp/voiceplane-mirror"
    assert rewrite_image_registry("voiceplane/agent:v1", reg) == (
        "registry.internal.corp/voiceplane-mirror/voiceplane/agent:v1"
    )
    assert rewrite_image_registry("ghcr.io/org/my-bot:2.0", reg) == (
        "registry.internal.corp/voiceplane-mirror/org/my-bot:2.0"
    )
    assert rewrite_image_registry("redis:7-alpine", reg) == (
        "registry.internal.corp/voiceplane-mirror/redis:7-alpine"
    )
    assert rewrite_image_registry("ghcr.io/org/my-bot:2.0", None) == "ghcr.io/org/my-bot:2.0"


def test_pod_builder_air_gap_registry_and_pull_secrets() -> None:
    spec = VoiceAgentSpec(
        image="ghcr.io/acme/voice-bot:1.0.0",
        imagePullSecrets=["agent-pull-secret"],
    )
    manifest = build_agent_pod_manifest(
        agent_name="voice-bot",
        namespace="voiceplane-agents",
        revision="abcdef123456",
        spec=spec,
        default_image_registry="registry.internal.corp/mirror/",
        default_image_pull_secrets=["global-regcred", "agent-pull-secret"],
    )
    container = manifest["spec"]["containers"][0]
    assert container["image"] == "registry.internal.corp/mirror/acme/voice-bot:1.0.0"
    assert manifest["spec"]["imagePullSecrets"] == [
        {"name": "global-regcred"},
        {"name": "agent-pull-secret"},
    ]
