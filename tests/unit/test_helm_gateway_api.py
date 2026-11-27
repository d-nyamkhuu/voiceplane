"""Helm chart rendering tests for Kubernetes Gateway API (HTTPRoute) and Ingress.

Renders start from helm_render.CLIENT_SIDE (see platform.clientSideRender in values.yaml and
tests/unit/test_chart_guards.py). The gateway's public path list is shared by both templates
(voiceplane.gatewayPublicPaths); /internal and /metrics must never be routed.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from helm_render import render_error, requires_helm

pytestmark = requires_helm

Render = Callable[..., list[dict[str, Any]]]
GATEWAY_BACKEND = [{"name": "voiceplane-gateway", "port": 8000}]
HTTPROUTE = ("gateway.httpRoute.enabled=true", "gateway.httpRoute.parentRefs[0].name=main-gateway")


def test_httproute_requires_parent_refs() -> None:
    render_error("gateway.httpRoute.enabled=true", message="gateway.httpRoute.parentRefs")


def test_httproute_gateway_and_dashboard_split_defaults(render: Render) -> None:
    (route,) = render(
        *HTTPROUTE,
        "gateway.httpRoute.parentRefs[0].namespace=gateway-system",
        show_only=["templates/httproute.yaml"],
    )
    assert route["apiVersion"] == "gateway.networking.k8s.io/v1"
    assert route["kind"] == "HTTPRoute"
    assert route["spec"]["parentRefs"] == [{"name": "main-gateway", "namespace": "gateway-system"}]

    rules = route["spec"]["rules"]
    assert len(rules) == 3

    # Rule 1: WebSocket rule disables request timeout
    assert rules[0]["matches"] == [{"path": {"type": "PathPrefix", "value": "/ws"}}]
    assert rules[0]["timeouts"] == {"request": "0s"}
    assert rules[0]["backendRefs"] == GATEWAY_BACKEND

    # Rule 2: API/Auth/SCIM/Healthz (no /metrics, no /internal)
    assert rules[1]["matches"] == [
        {"path": {"type": "PathPrefix", "value": "/v1"}},
        {"path": {"type": "PathPrefix", "value": "/auth"}},
        {"path": {"type": "PathPrefix", "value": "/scim"}},
        {"path": {"type": "Exact", "value": "/healthz"}},
    ]
    assert rules[1]["backendRefs"] == GATEWAY_BACKEND

    # Rule 3: SPA Dashboard served via Nginx service
    assert rules[2]["matches"] == [{"path": {"type": "PathPrefix", "value": "/"}}]
    assert rules[2]["backendRefs"] == [{"name": "voiceplane-dashboard", "port": 80}]


def test_httproute_dashboard_disabled_routes_only_public_gateway_paths(render: Render) -> None:
    (route,) = render(*HTTPROUTE, "dashboard.enabled=false", show_only=["templates/httproute.yaml"])
    paths = [m["path"]["value"] for rule in route["spec"]["rules"] for m in rule["matches"]]
    # Never a catch-all "/" to the gateway (would expose /internal/* and /metrics).
    assert sorted(paths) == sorted(["/ws", "/v1", "/auth", "/scim", "/healthz"])
    for rule in route["spec"]["rules"]:
        assert rule["backendRefs"] == GATEWAY_BACKEND


def test_ingress_dashboard_disabled_routes_only_public_gateway_paths(render: Render) -> None:
    docs = render(
        "gateway.ingress.enabled=true", "dashboard.enabled=false",
        show_only=["templates/gateway.yaml"],
    )  # fmt: skip
    (ing,) = [d for d in docs if d["kind"] == "Ingress"]
    paths = ing["spec"]["rules"][0]["http"]["paths"]
    assert [(p["path"], p["pathType"]) for p in paths] == [
        ("/v1", "Prefix"), ("/auth", "Prefix"), ("/scim", "Prefix"), ("/ws", "Prefix"),
        ("/healthz", "Exact"),
    ]  # fmt: skip
    assert {p["backend"]["service"]["name"] for p in paths} == {"voiceplane-gateway"}


def test_ingress_annotations_and_dashboard_catch_all(render: Render) -> None:
    docs = render(
        "gateway.ingress.enabled=true",
        "gateway.ingress.annotations.cert-manager\\.io/cluster-issuer=letsencrypt",
        show_only=["templates/gateway.yaml"],
    )
    (ing,) = [d for d in docs if d["kind"] == "Ingress"]
    assert ing["metadata"]["annotations"]["cert-manager.io/cluster-issuer"] == "letsencrypt"
    paths = ing["spec"]["rules"][0]["http"]["paths"]
    # The gateway paths are the dashboard-disabled list above; only "/" is added, to the SPA.
    assert [p["path"] for p in paths] == ["/v1", "/auth", "/scim", "/ws", "/healthz", "/"]
    assert paths[-1]["backend"]["service"]["name"] == "voiceplane-dashboard"


def test_httproute_livekit_signaling(render: Render) -> None:
    (lk,) = render(
        "livekit.httpRoute.enabled=true",
        "livekit.httpRoute.parentRefs[0].name=main-gateway",
        show_only=["templates/httproute.yaml"],
    )
    assert lk["metadata"]["name"] == "voiceplane-livekit"
    assert lk["spec"]["rules"][0]["timeouts"] == {"request": "0s"}
    # The backend is the livekit-server subchart's Service (its signaling port is 80).
    assert lk["spec"]["rules"][0]["backendRefs"] == [
        {"name": "voiceplane-livekit-server", "port": 80}
    ]
