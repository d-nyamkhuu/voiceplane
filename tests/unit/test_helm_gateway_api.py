"""Helm chart rendering tests for Kubernetes Gateway API (HTTPRoute) and legacy Ingress."""

from __future__ import annotations

import secrets
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[2] / "charts" / "pipecat-kubernetes"

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None, reason="helm binary not available in PATH"
)


# helm template has no cluster access: productionGuard accepts it only as a declared client-side
# render (see global.clientSideRender in values.yaml and tests/unit/test_chart_guards.py).
PROD_ARGS: tuple[str, ...] = (
    "--set", "global.clientSideRender=true",
    "--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32",
    "--set", "gateway.existingSecret=pipecat-app",
    "--set", f"gateway.proxySharedSecret={secrets.token_hex(24)}",
    "--set", f"livekit.apiKey=API{secrets.token_hex(8)}",
    "--set", f"livekit.apiSecret={secrets.token_hex(24)}",
    "--set", f"redis.password={secrets.token_hex(24)}",
)  # fmt: skip


def _helm_template(*extra_args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "pipecat", str(CHART_DIR), *PROD_ARGS, *extra_args],
        capture_output=True,
        text=True,
        check=check,
    )


def test_httproute_requires_parent_refs() -> None:
    res = _helm_template("--set", "gateway.httpRoute.enabled=true", check=False)
    assert res.returncode != 0
    assert "gateway.httpRoute.parentRefs" in res.stderr


def test_httproute_gateway_and_dashboard_split_defaults() -> None:
    res = _helm_template(
        "--set",
        "gateway.httpRoute.enabled=true",
        "--set",
        "gateway.httpRoute.parentRefs[0].name=main-gateway",
        "--set",
        "gateway.httpRoute.parentRefs[0].namespace=gateway-system",
        "--show-only",
        "templates/httproute.yaml",
    )
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    assert len(docs) == 1
    route = docs[0]
    assert route["apiVersion"] == "gateway.networking.k8s.io/v1"
    assert route["kind"] == "HTTPRoute"
    assert route["spec"]["parentRefs"] == [{"name": "main-gateway", "namespace": "gateway-system"}]

    rules = route["spec"]["rules"]
    assert len(rules) == 3

    # Rule 1: WebSocket rule disables request timeout
    assert rules[0]["matches"] == [{"path": {"type": "PathPrefix", "value": "/ws"}}]
    assert rules[0]["timeouts"] == {"request": "0s"}
    assert rules[0]["backendRefs"] == [{"name": "pipecat-gateway", "port": 8000}]

    # Rule 2: API/Auth/SCIM/Healthz — /metrics not exposed by default
    api_paths = [m["path"]["value"] for m in rules[1]["matches"]]
    assert api_paths == ["/v1", "/auth", "/scim", "/healthz"]
    assert "/metrics" not in api_paths
    assert rules[1]["backendRefs"] == [{"name": "pipecat-gateway", "port": 8000}]

    # Rule 3: SPA Dashboard served via Nginx service
    assert rules[2]["matches"] == [{"path": {"type": "PathPrefix", "value": "/"}}]
    assert rules[2]["backendRefs"] == [{"name": "pipecat-dashboard", "port": 80}]


def test_httproute_dashboard_disabled_routes_only_public_gateway_paths() -> None:
    res = _helm_template(
        "--set",
        "gateway.httpRoute.enabled=true",
        "--set",
        "gateway.httpRoute.parentRefs[0].name=main-gateway",
        "--set",
        "dashboard.enabled=false",
        "--show-only",
        "templates/httproute.yaml",
    )
    route = next(d for d in yaml.safe_load_all(res.stdout) if d)
    paths = [m["path"]["value"] for rule in route["spec"]["rules"] for m in rule["matches"]]
    # Never a catch-all "/" to the gateway (would expose /internal/* and /metrics).
    assert sorted(paths) == sorted(["/ws", "/v1", "/auth", "/scim", "/healthz"])
    for rule in route["spec"]["rules"]:
        assert rule["backendRefs"] == [{"name": "pipecat-gateway", "port": 8000}]


def test_ingress_dashboard_disabled_routes_only_public_gateway_paths() -> None:
    res = _helm_template(
        "--set",
        "gateway.ingress.enabled=true",
        "--set",
        "dashboard.enabled=false",
        "--show-only",
        "templates/gateway.yaml",
    )
    ing = next(d for d in yaml.safe_load_all(res.stdout) if d and d.get("kind") == "Ingress")
    paths = ing["spec"]["rules"][0]["http"]["paths"]
    assert [p["path"] for p in paths] == ["/v1", "/auth", "/scim", "/ws", "/healthz"]
    assert {p["backend"]["service"]["name"] for p in paths} == {"pipecat-gateway"}


def test_httproute_livekit_signaling() -> None:
    res = _helm_template(
        "--set",
        "livekit.httpRoute.enabled=true",
        "--set",
        "livekit.httpRoute.parentRefs[0].name=main-gateway",
        "--show-only",
        "templates/httproute.yaml",
    )
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    assert len(docs) == 1
    lk = docs[0]
    assert lk["metadata"]["name"] == "pipecat-livekit"
    assert lk["spec"]["rules"][0]["timeouts"] == {"request": "0s"}
    assert lk["spec"]["rules"][0]["backendRefs"] == [{"name": "pipecat-livekit", "port": 7880}]


def test_legacy_ingress_annotations_and_metrics_guard() -> None:
    res = _helm_template(
        "--set",
        "gateway.ingress.enabled=true",
        "--set",
        "gateway.ingress.annotations.cert-manager\\.io/cluster-issuer=letsencrypt",
        "--show-only",
        "templates/gateway.yaml",
    )
    ingresses = [d for d in yaml.safe_load_all(res.stdout) if d and d.get("kind") == "Ingress"]
    assert len(ingresses) == 1
    ing = ingresses[0]
    assert ing["metadata"]["annotations"]["cert-manager.io/cluster-issuer"] == "letsencrypt"
    paths = [p["path"] for p in ing["spec"]["rules"][0]["http"]["paths"]]
    assert "/metrics" not in paths
    assert not any(p.startswith("/internal") for p in paths)
    assert "/ws" in paths
    assert "/" in paths
    root = next(p for p in ing["spec"]["rules"][0]["http"]["paths"] if p["path"] == "/")
    assert root["backend"]["service"]["name"] == "pipecat-dashboard"
