"""Render the Helm chart for tests: `helm template` plus parsed manifests and lookup helpers.

`sets` are `key=value` strings passed as `--set`. Every render starts from `base` (default
CLIENT_SIDE): helm template has no cluster access, so productionGuard only accepts it as a declared
client-side (GitOps) render with the inputs that keep it safe and stable. Pass `base=GUARD_OFF` (or
any other tuple of sets) to start elsewhere, and raw helm flags (`--set-string`, `--kube-version`,
...) through `args`.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART_DIR = ROOT / "charts" / "voiceplane"
KIND_VALUES = ROOT / "deploy" / "kind" / "values-kind.yaml"
APP_VERSION = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]

requires_helm = pytest.mark.skipif(
    shutil.which("helm") is None, reason="helm binary not available in PATH"
)


def strong_secret() -> str:
    return secrets.token_hex(24)


API_CIDR: tuple[str, ...] = ("networkPolicy.apiServerCidrs[0]=172.18.0.2/32",)
# gateway.proxySharedSecret is absent: with gateway.existingSecret it comes from that Secret.
# livekit.apiKey keeps its default ("voiceplane"): it is a non-secret identifier that must match
# the literal livekit-server.livekit.webhook.api_key.
INFRA_SECRETS: tuple[str, ...] = (
    f"livekit.apiSecret={strong_secret()}",
    f"redis.password={strong_secret()}",
)
# coturn.sharedSecret is deliberately absent: renders that enable coturn must supply it.
CLIENT_SIDE: tuple[str, ...] = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    *INFRA_SECRETS,
)
# Chart-generated secrets can only be observed offline with the guard off.
GUARD_OFF: tuple[str, ...] = ("platform.productionGuard=false",)


def helm_template(
    *sets: str,
    base: Iterable[str] = CLIENT_SIDE,
    values_files: Iterable[str | Path] = (),
    args: Iterable[str] = (),
    show_only: Iterable[str] = (),
    release: str = "voiceplane",
    namespace: str = "voiceplane-system",
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run helm template and return the completed process (stdout = manifests, stderr = errors)."""
    cmd = ["helm", "template", release, str(CHART_DIR), "--namespace", namespace]
    for f in values_files:
        cmd += ["-f", str(f)]
    for s in (*base, *sets):
        cmd += ["--set", s]
    for t in show_only:
        cmd += ["--show-only", t]
    cmd += list(args)
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def render(*sets: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Render and return the non-empty manifests (same keywords as helm_template)."""
    res = helm_template(*sets, check=False, **kwargs)
    assert res.returncode == 0, res.stderr
    return [d for d in yaml.safe_load_all(res.stdout) if d]


def render_error(*sets: str, message: str, **kwargs: Any) -> str:
    """Assert the render fails with `message` in stderr; return stderr."""
    res = helm_template(*sets, check=False, **kwargs)
    assert res.returncode != 0, sets
    assert message in res.stderr, (sets, res.stderr)
    return res.stderr


def find(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def secret_data(docs: list[dict[str, Any]], name: str) -> dict[str, str]:
    """Decoded data of a rendered Secret (the chart renders base64 data, not stringData)."""
    import base64

    data = find(docs, "Secret", name).get("data") or {}
    return {k: base64.b64decode(v).decode() for k, v in data.items()}


def container(docs: list[dict[str, Any]], deployment: str) -> dict[str, Any]:
    """The Deployment's first container. Variables it takes from rendered ConfigMaps through
    envFrom are folded into its env (as plain values, before its own env, which wins), so tests
    see the environment the pod gets."""
    c = find(docs, "Deployment", deployment)["spec"]["template"]["spec"]["containers"][0]
    from_maps: list[dict[str, Any]] = []
    for src in c.get("envFrom", []):
        ref = src.get("configMapRef")
        cms = [d for d in docs if d["kind"] == "ConfigMap" and ref
               and d["metadata"]["name"] == ref["name"]]  # fmt: skip
        if cms:
            from_maps += [{"name": k, "value": v} for k, v in (cms[0].get("data") or {}).items()]
    if not from_maps:
        return c
    own = {e["name"] for e in c.get("env", [])}
    return {**c, "env": [e for e in from_maps if e["name"] not in own] + c.get("env", [])}


def env(c: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in c.get("env", [])}
