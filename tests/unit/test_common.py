"""Unit tests for pipecat_k8s_common: CRD models, revision hashing, profiles, and auth."""

from __future__ import annotations

import pytest
from pipecat_k8s_common.auth import (
    mint_session_token,
    verify_bearer_token,
    verify_session_token,
)
from pipecat_k8s_common.crd import EnvVarSpec, PipecatAgentSpec, ScalingSpec, compute_revision
from pipecat_k8s_common.profiles import resolve_resources


def test_scaling_bounds_validation() -> None:
    with pytest.raises(ValueError, match="minAgents cannot exceed maxAgents"):
        ScalingSpec(minAgents=5, maxAgents=2)


def test_revision_hash_ignores_scaling_but_tracks_template_changes() -> None:
    spec_a = PipecatAgentSpec(
        image="repo/bot:v1",
        scaling=ScalingSpec(minAgents=1, maxAgents=5),
    )
    spec_b = PipecatAgentSpec(
        image="repo/bot:v1",
        scaling=ScalingSpec(minAgents=4, maxAgents=20),
    )
    spec_c = PipecatAgentSpec(
        image="repo/bot:v2",
        scaling=ScalingSpec(minAgents=1, maxAgents=5),
    )
    spec_d = PipecatAgentSpec(
        image="repo/bot:v1",
        env=[EnvVarSpec(name="FOO", value="bar")],
    )

    assert compute_revision(spec_a) == compute_revision(spec_b)
    assert compute_revision(spec_a) != compute_revision(spec_c)
    assert compute_revision(spec_a) != compute_revision(spec_d)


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
