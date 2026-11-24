"""productionGuard regression tests for the 2026-11-24 post-remediation review (E1-E4, E6).

helm template has no cluster access, so every passing render starts from PROD_ARGS: a declared
client-side (GitOps) render with the inputs the guard requires. Negative cases start from that
clean baseline and assert the specific guard message, so they cannot pass for an unrelated reason.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART_DIR = ROOT / "charts" / "pipecat-kubernetes"
KIND_VALUES = ROOT / "deploy" / "kind" / "values-kind.yaml"
APP_VERSION = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"]
REGISTRY = "ghcr.io/d-nyamkhuu"

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None, reason="helm binary not available in PATH"
)


def _secret() -> str:
    return secrets.token_hex(24)


API_CIDR = ("--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32")
INFRA_SECRETS: tuple[str, ...] = (
    "--set", f"gateway.proxySharedSecret={_secret()}",
    "--set", f"livekit.apiKey=API{secrets.token_hex(8)}",
    "--set", f"livekit.apiSecret={_secret()}",
    "--set", f"redis.password={_secret()}",
)  # fmt: skip
PROD_ARGS: tuple[str, ...] = (
    "--set", "global.clientSideRender=true",
    *API_CIDR,
    "--set", "gateway.existingSecret=pipecat-app",
    *INFRA_SECRETS,
)  # fmt: skip


def _render(
    *args: str, check: bool = True, base: tuple[str, ...] = PROD_ARGS
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "helm", "template", "pipecat", str(CHART_DIR), "--namespace", "pipecat-system",
            *base, *args,
        ],
        capture_output=True,
        text=True,
        check=check,
    )  # fmt: skip


def _docs(*args: str, base: tuple[str, ...] = PROD_ARGS) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(_render(*args, base=base).stdout) if d]


def _fails(*args: str, message: str, base: tuple[str, ...] = PROD_ARGS) -> None:
    res = _render(*args, check=False, base=base)
    assert res.returncode != 0, args
    assert message in res.stderr, (args, res.stderr)


def _find(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def _container(docs: list[dict[str, Any]], deployment: str) -> dict[str, Any]:
    return _find(docs, "Deployment", deployment)["spec"]["template"]["spec"]["containers"][0]


def _env(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in container.get("env", [])}


def test_baseline_passes_the_guard() -> None:
    res = _render()
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------- E1: images


def test_first_party_images_are_registry_qualified_at_app_version() -> None:
    docs = _docs()
    for name in ("gateway", "operator", "dashboard"):
        assert _container(docs, f"pipecat-{name}")["image"] == (
            f"{REGISTRY}/pipecat-k8s/{name}:{APP_VERSION}"
        ), name
    gw = _env(_container(docs, "pipecat-gateway"))
    assert gw["PIPECAT_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/pipecat-k8s/runner-base:{APP_VERSION}"
    )
    # The first-party registry does not touch third-party or tenant images.
    assert _container(docs, "pipecat-livekit")["image"].startswith("livekit/livekit-server:")
    assert _container(docs, "pipecat-redis")["image"].startswith("valkey/valkey:")
    assert "PIPECAT_DEFAULT_IMAGE_REGISTRY" not in _env(_container(docs, "pipecat-operator"))


def test_qualified_repositories_are_used_verbatim() -> None:
    docs = _docs(
        "--set", "gateway.image.repository=registry.corp/team/gateway",
        "--set", "gateway.image.tag=1.2.3",
        "--set", "gateway.defaultRunnerImage=registry.corp/team/runner:4.5.6",
    )  # fmt: skip
    assert _container(docs, "pipecat-gateway")["image"] == "registry.corp/team/gateway:1.2.3"
    gw = _env(_container(docs, "pipecat-gateway"))
    assert gw["PIPECAT_DEFAULT_RUNNER_IMAGE"]["value"] == "registry.corp/team/runner:4.5.6"
    docs = _docs("--set", "gateway.defaultRunnerImage=pipecat-k8s/runner-base:7.8.9")
    gw = _env(_container(docs, "pipecat-gateway"))
    assert gw["PIPECAT_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/pipecat-k8s/runner-base:7.8.9"
    )


def test_mirror_registry_rewrites_every_image_once() -> None:
    mirror = "registry.corp/mirror"
    docs = _docs("--set", f"global.mirrorRegistry={mirror}")
    assert _container(docs, "pipecat-gateway")["image"] == (
        f"{mirror}/d-nyamkhuu/pipecat-k8s/gateway:{APP_VERSION}"
    )
    assert _container(docs, "pipecat-livekit")["image"].startswith(f"{mirror}/livekit/")
    assert _container(docs, "pipecat-redis")["image"].startswith(f"{mirror}/valkey/")
    op = _env(_container(docs, "pipecat-operator"))
    assert op["PIPECAT_DEFAULT_IMAGE_REGISTRY"]["value"] == mirror
    # The operator mirrors tenant images (including the default runner) itself.
    gw = _env(_container(docs, "pipecat-gateway"))
    assert gw["PIPECAT_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/pipecat-k8s/runner-base:{APP_VERSION}"
    )


def test_guard_rejects_unqualified_or_mutable_first_party_images() -> None:
    for args, message in (
        (("--set", "global.imageRegistry="), 'operator.image "pipecat-k8s/operator:'),
        (("--set", "gateway.image.tag=dev"), "gateway.image"),
        (("--set", "gateway.image.tag=latest"), 'mutable tag "latest"'),
        (("--set", "dashboard.image.tag=dev"), 'dashboard.image "ghcr.io/d-nyamkhuu/'),
        (("--set", "gateway.runnerImage.tag=dev"), "gateway.runnerImage"),
        (("--set", "gateway.defaultRunnerImage=docker.io/acme/runner"), 'mutable tag "latest"'),
        (("--set", "gateway.defaultRunnerImage=localhost:5000/runner"), 'mutable tag "latest"'),
    ):
        _fails(*args, message=message)
    # A digest makes a dev tag acceptable; localhost is a registry host.
    digest = "sha256:" + "b" * 64
    _render("--set", "gateway.image.tag=dev", "--set", f"gateway.image.digest={digest}")
    _render("--set", "operator.image.repository=localhost:5000/op", "--set", "operator.image.tag=1")


def test_kind_values_use_local_dev_images_with_a_narrow_opt_out() -> None:
    kind = yaml.safe_load(KIND_VALUES.read_text(encoding="utf-8"))
    assert kind["global"]["imageRegistry"] == ""
    assert kind["global"]["allowLocalDevImages"] is True
    assert "productionGuard" not in kind["global"]
    assert "auth" not in kind.get("gateway", {})
    docs = _docs("-f", str(KIND_VALUES))
    for name in ("gateway", "operator", "dashboard"):
        assert _container(docs, f"pipecat-{name}")["image"] == f"pipecat-k8s/{name}:dev"
    gw = _env(_container(docs, "pipecat-gateway"))
    assert gw["PIPECAT_DEFAULT_RUNNER_IMAGE"]["value"] == "pipecat-k8s/runner-base:dev"
    _fails(
        "-f", str(KIND_VALUES), "--set", "global.allowLocalDevImages=false",
        message="has no registry host",
    )  # fmt: skip


# ---------------------------------------------------------------- E2: credentials and switches


def test_guard_rejects_weak_static_api_keys() -> None:
    strong = _secret()
    for field in ("privateApiKeys", "publicApiKeys"):
        for value, message in (
            ("dev-token", "is a published development default"),
            ("pk_dev_test", "is a published development default"),
            ("changeme", "is a published development default"),
            ("a", "must be at least 32 characters"),
            (f"{strong}\\,short", f"gateway.{field}[1] must be at least 32"),
        ):
            _fails("--set", f"gateway.{field}={value}", message=f"gateway.{field}")
            _fails("--set", f"gateway.{field}={value}", message=message)
        _render("--set", f"gateway.{field}={strong}\\, {_secret()}")


def test_guard_rejects_weak_scim_token_and_oauth_client_secret() -> None:
    _fails("--set", "gateway.auth.scim.bearerToken=changeme", message="scim.bearerToken is a")
    _fails("--set", "gateway.auth.scim.bearerToken=x", message="scim.bearerToken must be at least")
    _render("--set", f"gateway.auth.scim.bearerToken={_secret()}")
    oauth = (
        "--set", "gateway.auth.oauth2.enabled=true",
        "--set", "gateway.auth.oauth2.allowedDomains=example.com",
    )  # fmt: skip
    _fails(*oauth, "--set", "gateway.auth.oauth2.clientSecret=changeme", message="clientSecret is")
    _fails(*oauth, "--set", "gateway.auth.oauth2.clientSecret=short", message="clientSecret must")
    _render(*oauth, "--set", "gateway.auth.oauth2.clientSecret=GOCSPX-abcdefghijklmnopqrstuvwxyz")


def test_guard_rejects_dangerous_switches() -> None:
    _fails("--set", "gateway.auth.mode=optional", message="gateway.auth.mode=optional")
    _fails("--set", "global.allowInsecureDefaults=true", message="global.allowInsecureDefaults")
    _fails("--set", "rbac.admissionPolicy.enabled=false", message="rbac.admissionPolicy.enabled")


@pytest.mark.parametrize(
    "namespace", ["kube-system", "kube-public", "kube-node-lease", "default", "pipecat-system"]
)
def test_guard_rejects_reserved_agents_namespace(namespace: str) -> None:
    _fails("--set", f"global.agentsNamespace={namespace}", message="is reserved")


def test_saml_requires_restricted_registration_and_pinned_idp() -> None:
    saml = ("--set", "gateway.auth.saml.enabled=true")
    # Open-registration guard applies even with the guard off (like OAuth).
    _fails(*saml, message="allowOpenRegistration=true", base=(
        "--set", "global.productionGuard=false", *API_CIDR,
    ))  # fmt: skip
    _fails(*saml, "--set", "gateway.auth.saml.allowedDomains=example.com", message="idpX509Cert")
    idp = (
        *saml,
        "--set", "gateway.auth.saml.idpSsoUrl=https://idp.example.com/sso",
        "--set", "gateway.auth.saml.idpEntityId=https://idp.example.com",
        "--set", "gateway.auth.saml.idpX509Cert=MIIBszCCAVmgAwIBAgIU",
    )  # fmt: skip
    _render(*idp, "--set", "gateway.auth.saml.allowedDomains=example.com")
    _render(*idp, "--set", "gateway.auth.saml.allowOpenRegistration=true")
    _fails(
        *idp, "--set", "gateway.auth.saml.allowOpenRegistration=true",
        "--set", "gateway.auth.saml.defaultRole=admin",
        message="saml.allowOpenRegistration=true gives every IdP account",
    )  # fmt: skip
    _fails(
        "--set", "gateway.auth.oauth2.enabled=true",
        "--set", "gateway.auth.oauth2.allowOpenRegistration=true",
        "--set", "gateway.auth.oauth2.defaultRole=operator",
        message="oauth2.allowOpenRegistration=true gives every IdP account",
    )  # fmt: skip


def test_saml_and_scim_default_roles_are_validated() -> None:
    for field in ("saml", "scim"):
        _fails(
            "--set", f"gateway.auth.{field}.defaultRole=superuser",
            message=f"gateway.auth.{field}.defaultRole must be",
        )  # fmt: skip


# ---------------------------------------------------------------- E3: no cluster access


def test_client_side_render_must_be_declared_with_its_inputs() -> None:
    _fails(base=(), message="rendering without cluster access")
    _fails(base=API_CIDR, message="rendering without cluster access")
    _fails(
        base=("--set", "global.clientSideRender=true", *API_CIDR, *INFRA_SECRETS),
        message="global.clientSideRender=true requires gateway.existingSecret",
    )  # fmt: skip
    _fails(
        base=(
            "--set", "global.clientSideRender=true", *API_CIDR,
            "--set", "gateway.existingSecret=pipecat-app",
        ),
        message="set gateway.proxySharedSecret, livekit.apiKey, livekit.apiSecret, redis.password",
    )  # fmt: skip
    _fails("--set", "coturn.enabled=true", message="set coturn.sharedSecret explicitly")
    _render("--set", "coturn.enabled=true", "--set", f"coturn.sharedSecret={_secret()}")


def test_client_side_render_is_stable() -> None:
    every_component = (
        "--set", "coturn.enabled=true", "--set", f"coturn.sharedSecret={_secret()}",
        "--set", "livekitSip.enabled=true", "--set", "livekitEgress.enabled=true",
        "--set", "gateway.httpRoute.enabled=true",
        "--set", "gateway.httpRoute.parentRefs[0].name=gw",
        "--set", "observability.serviceMonitor.enabled=true",
    )  # fmt: skip
    first, second = _render(*every_component).stdout, _render(*every_component).stdout
    assert first == second


def test_guard_requires_api_server_cidrs_without_cluster_access() -> None:
    base = (
        "--set", "global.clientSideRender=true",
        "--set", "gateway.existingSecret=pipecat-app",
        *INFRA_SECRETS,
    )  # fmt: skip
    _fails(base=base, message="set networkPolicy.apiServerCidrs")


def test_api_server_egress_rule_is_never_port_only() -> None:
    docs = _docs(base=("--set", "global.productionGuard=false"))
    for name in ("pipecat-gateway-egress", "pipecat-operator-egress"):
        spec = _find(docs, "NetworkPolicy", name)["spec"]
        for rule in spec["egress"]:
            assert rule.get("to"), (name, rule)
        assert not any(
            p.get("port") == 6443 for r in spec["egress"] for p in r.get("ports", [])
        ), name


# ---------------------------------------------------------------- E4: Kubernetes version


def test_chart_requires_kubernetes_1_30() -> None:
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["kubeVersion"] == ">=1.30.0-0"
    _fails("--kube-version", "1.29.0", message="kubeVersion")
    _render("--kube-version", "1.30.0")


# ---------------------------------------------------------------- E6: tenant quota JSON wiring


def test_tenant_quota_extensions_reach_the_gateway() -> None:
    docs = _docs("--set-string", "tenantDefaults.resourceQuota.hard.requests\\.nvidia\\.com/gpu=2")
    quota = _find(docs, "ResourceQuota", "pipecat-tenant-quota")["spec"]["hard"]
    assert quota["requests.nvidia.com/gpu"] == "2"
    env = _env(_container(docs, "pipecat-gateway"))
    assert '"requests.nvidia.com/gpu":"2"' in env["PIPECAT_TENANT_RESOURCE_QUOTA_JSON"]["value"]
    assert '"count/pipecatagents.pipecat.ai"' in env["PIPECAT_TENANT_RESOURCE_QUOTA_JSON"]["value"]
