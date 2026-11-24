"""Pipecat Cloud-compatible agent compute profiles and custom K8s resource resolution."""

from typing import Any

AGENT_PROFILES: dict[str, dict[str, dict[str, str]]] = {
    "agent-1x": {
        "requests": {"cpu": "500m", "memory": "1Gi"},
        "limits": {"cpu": "1000m", "memory": "1Gi"},
    },
    "agent-2x": {
        "requests": {"cpu": "1000m", "memory": "2Gi"},
        "limits": {"cpu": "2000m", "memory": "2Gi"},
    },
    "agent-3x": {
        "requests": {"cpu": "1500m", "memory": "3Gi"},
        "limits": {"cpu": "3000m", "memory": "3Gi"},
    },
    "agent-gpu-small": {
        "requests": {"cpu": "2000m", "memory": "8Gi", "nvidia.com/gpu": "1"},
        "limits": {"cpu": "4000m", "memory": "8Gi", "nvidia.com/gpu": "1"},
    },
}


def resolve_resources(
    agent_profile: str | None = None,
    custom_resources: dict[str, Any] | None = None,
) -> dict[str, dict[str, str]]:
    """Resolve Kubernetes container resource requests/limits from profile and custom overrides."""
    base_profile = AGENT_PROFILES.get(agent_profile or "agent-1x", AGENT_PROFILES["agent-1x"])
    resolved: dict[str, dict[str, str]] = {
        "requests": dict(base_profile["requests"]),
        "limits": dict(base_profile["limits"]),
    }

    if custom_resources:
        for section in ("requests", "limits"):
            if section in custom_resources and isinstance(custom_resources[section], dict):
                resolved[section].update(
                    {str(k): str(v) for k, v in custom_resources[section].items() if v is not None}
                )
        # Allow flat shorthand: {"cpu": "2", "memory": "4Gi", "gpu": "1"}
        if "cpu" in custom_resources and isinstance(custom_resources["cpu"], str):
            resolved["requests"]["cpu"] = custom_resources["cpu"]
            resolved["limits"]["cpu"] = custom_resources["cpu"]
        if "memory" in custom_resources and isinstance(custom_resources["memory"], str):
            resolved["requests"]["memory"] = custom_resources["memory"]
            resolved["limits"]["memory"] = custom_resources["memory"]
        if "gpu" in custom_resources and custom_resources["gpu"]:
            gpu_val = str(custom_resources["gpu"])
            resolved["requests"]["nvidia.com/gpu"] = gpu_val
            resolved["limits"]["nvidia.com/gpu"] = gpu_val

    return resolved
