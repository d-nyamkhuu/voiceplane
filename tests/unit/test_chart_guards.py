"""productionGuard regression tests for the 2026-11-24 post-remediation review (E1-E4, E6).

helm template has no cluster access, so every passing render starts from helm_render.CLIENT_SIDE:
a declared client-side (GitOps) render with the inputs the guard requires. Negative cases start
from that clean baseline and assert the specific guard message, so they cannot pass for an
unrelated reason.
"""

from __future__ import annotations

import pytest
import yaml
from helm_render import (
    API_CIDR,
    APP_VERSION,
    CHART_DIR,
    GUARD_OFF,
    INFRA_SECRETS,
    KIND_VALUES,
    container,
    env,
    find,
    helm_template,
    render,
    render_error,
    requires_helm,
    strong_secret,
)

REGISTRY = "ghcr.io/d-nyamkhuu"

pytestmark = requires_helm


def test_baseline_passes_the_guard() -> None:
    res = helm_template(check=False)
    assert res.returncode == 0, res.stderr


# ---------------------------------------------------------------- E1: images


def test_first_party_images_are_registry_qualified_at_app_version() -> None:
    docs = render()
    for name in ("gateway", "operator", "dashboard"):
        assert container(docs, f"voiceplane-{name}")["image"] == (
            f"{REGISTRY}/voiceplane/{name}:{APP_VERSION}"
        ), name
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/voiceplane/runner-base:{APP_VERSION}"
    )
    # The first-party registry does not touch third-party or tenant images.
    assert container(docs, "voiceplane-livekit")["image"].startswith("livekit/livekit-server:")
    assert container(docs, "voiceplane-redis")["image"].startswith("valkey/valkey:")
    assert "VOICEPLANE_DEFAULT_IMAGE_REGISTRY" not in env(container(docs, "voiceplane-operator"))


def test_qualified_repositories_are_used_verbatim() -> None:
    docs = render(
        "gateway.image.repository=registry.corp/team/gateway",
        "gateway.image.tag=1.2.3",
        "gateway.defaultRunnerImage=registry.corp/team/runner:4.5.6",
    )
    assert container(docs, "voiceplane-gateway")["image"] == "registry.corp/team/gateway:1.2.3"
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_DEFAULT_RUNNER_IMAGE"]["value"] == "registry.corp/team/runner:4.5.6"
    docs = render("gateway.defaultRunnerImage=voiceplane/runner-base:7.8.9")
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/voiceplane/runner-base:7.8.9"
    )


def test_mirror_registry_rewrites_every_image_once() -> None:
    mirror = "registry.corp/mirror"
    docs = render(f"global.mirrorRegistry={mirror}")
    assert container(docs, "voiceplane-gateway")["image"] == (
        f"{mirror}/d-nyamkhuu/voiceplane/gateway:{APP_VERSION}"
    )
    assert container(docs, "voiceplane-livekit")["image"].startswith(f"{mirror}/livekit/")
    assert container(docs, "voiceplane-redis")["image"].startswith(f"{mirror}/valkey/")
    op = env(container(docs, "voiceplane-operator"))
    assert op["VOICEPLANE_DEFAULT_IMAGE_REGISTRY"]["value"] == mirror
    # The operator mirrors tenant images (including the default runner) itself.
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_DEFAULT_RUNNER_IMAGE"]["value"] == (
        f"{REGISTRY}/voiceplane/runner-base:{APP_VERSION}"
    )


def test_guard_rejects_unqualified_or_mutable_first_party_images() -> None:
    for value, message in (
        ("global.imageRegistry=", 'operator.image "voiceplane/operator:'),
        ("gateway.image.tag=dev", "gateway.image"),
        ("gateway.image.tag=latest", 'mutable tag "latest"'),
        ("dashboard.image.tag=dev", 'dashboard.image "ghcr.io/d-nyamkhuu/'),
        ("gateway.runnerImage.tag=dev", "gateway.runnerImage"),
        ("gateway.defaultRunnerImage=docker.io/acme/runner", 'mutable tag "latest"'),
        ("gateway.defaultRunnerImage=localhost:5000/runner", 'mutable tag "latest"'),
    ):
        render_error(value, message=message)
    # A digest makes a dev tag acceptable; localhost is a registry host.
    render("gateway.image.tag=dev", f"gateway.image.digest=sha256:{'b' * 64}")
    render("operator.image.repository=localhost:5000/op", "operator.image.tag=1")


def test_kind_values_use_local_dev_images_with_a_narrow_opt_out() -> None:
    kind = yaml.safe_load(KIND_VALUES.read_text(encoding="utf-8"))
    assert kind["global"]["imageRegistry"] == ""
    assert kind["global"]["allowLocalDevImages"] is True
    assert "productionGuard" not in kind["global"]
    assert "auth" not in kind.get("gateway", {})
    docs = render(values_files=[KIND_VALUES])
    for name in ("gateway", "operator", "dashboard"):
        assert container(docs, f"voiceplane-{name}")["image"] == f"voiceplane/{name}:dev"
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_DEFAULT_RUNNER_IMAGE"]["value"] == "voiceplane/runner-base:dev"
    render_error(
        "global.allowLocalDevImages=false", values_files=[KIND_VALUES],
        message="has no registry host",
    )  # fmt: skip


# ---------------------------------------------------------------- E2: credentials and switches


def test_guard_rejects_weak_static_api_keys() -> None:
    strong = strong_secret()
    for field in ("privateApiKeys", "publicApiKeys"):
        for value, message in (
            ("dev-token", "is a published development default"),
            ("pk_dev_test", "is a published development default"),
            ("changeme", "is a published development default"),
            ("a", "must be at least 32 characters"),
            (f"{strong}\\,short", f"gateway.{field}[1] must be at least 32"),
        ):
            stderr = render_error(f"gateway.{field}={value}", message=message)
            assert f"gateway.{field}" in stderr
        render(f"gateway.{field}={strong}\\, {strong_secret()}")


def test_guard_rejects_weak_scim_token_and_oauth_client_secret() -> None:
    render_error("gateway.auth.scim.bearerToken=changeme", message="scim.bearerToken is a")
    render_error("gateway.auth.scim.bearerToken=x", message="scim.bearerToken must be at least")
    render(f"gateway.auth.scim.bearerToken={strong_secret()}")
    oauth = ("gateway.auth.oauth2.enabled=true", "gateway.auth.oauth2.allowedDomains=example.com")
    render_error(*oauth, "gateway.auth.oauth2.clientSecret=changeme", message="clientSecret is")
    render_error(*oauth, "gateway.auth.oauth2.clientSecret=short", message="clientSecret must")
    render(*oauth, "gateway.auth.oauth2.clientSecret=GOCSPX-abcdefghijklmnopqrstuvwxyz")


def test_guard_rejects_dangerous_switches() -> None:
    render_error("gateway.auth.mode=optional", message="gateway.auth.mode=optional")
    render_error("global.allowInsecureDefaults=true", message="global.allowInsecureDefaults")
    render_error("rbac.admissionPolicy.enabled=false", message="rbac.admissionPolicy.enabled")


@pytest.mark.parametrize(
    "namespace", ["kube-system", "kube-public", "kube-node-lease", "default", "voiceplane-system"]
)
def test_guard_rejects_reserved_agents_namespace(namespace: str) -> None:
    render_error(f"global.agentsNamespace={namespace}", message="is reserved")


def test_saml_requires_restricted_registration_and_pinned_idp() -> None:
    saml = "gateway.auth.saml.enabled=true"
    # Open-registration guard applies even with the guard off (like OAuth).
    render_error(saml, base=(*GUARD_OFF, *API_CIDR), message="allowOpenRegistration=true")
    render_error(saml, "gateway.auth.saml.allowedDomains=example.com", message="idpX509Cert")
    idp = (
        saml,
        "gateway.auth.saml.idpSsoUrl=https://idp.example.com/sso",
        "gateway.auth.saml.idpEntityId=https://idp.example.com",
        "gateway.auth.saml.idpX509Cert=MIIBszCCAVmgAwIBAgIU",
    )
    render(*idp, "gateway.auth.saml.allowedDomains=example.com")
    render(*idp, "gateway.auth.saml.allowOpenRegistration=true")
    render_error(
        *idp, "gateway.auth.saml.allowOpenRegistration=true", "gateway.auth.saml.defaultRole=admin",
        message="saml.allowOpenRegistration=true gives every IdP account",
    )  # fmt: skip
    render_error(
        "gateway.auth.oauth2.enabled=true",
        "gateway.auth.oauth2.allowOpenRegistration=true",
        "gateway.auth.oauth2.defaultRole=operator",
        message="oauth2.allowOpenRegistration=true gives every IdP account",
    )


# ---------------------------------------------------------------- E3: no cluster access


def test_client_side_render_must_be_declared_with_its_inputs() -> None:
    render_error(base=(), message="rendering without cluster access")
    render_error(base=API_CIDR, message="rendering without cluster access")
    render_error(
        base=("global.clientSideRender=true", *API_CIDR, *INFRA_SECRETS),
        message="global.clientSideRender=true requires gateway.existingSecret",
    )
    render_error(
        base=("global.clientSideRender=true", *API_CIDR, "gateway.existingSecret=voiceplane-app"),
        message="set redis.password (or redis.existingSecret), livekit.apiKey (or "
        "livekit.existingSecret), livekit.apiSecret (or livekit.existingSecret)",
    )
    render_error(
        "coturn.enabled=true", message="set coturn.sharedSecret (or coturn.existingSecret)"
    )
    render("coturn.enabled=true", f"coturn.sharedSecret={strong_secret()}")


def test_client_side_render_is_stable() -> None:
    every_component = (
        "coturn.enabled=true", f"coturn.sharedSecret={strong_secret()}",
        "livekitSip.enabled=true", "livekitEgress.enabled=true",
        "gateway.httpRoute.enabled=true", "gateway.httpRoute.parentRefs[0].name=gw",
        "observability.serviceMonitor.enabled=true",
    )  # fmt: skip
    assert helm_template(*every_component).stdout == helm_template(*every_component).stdout


def test_guard_requires_api_server_cidrs_without_cluster_access() -> None:
    base = ("global.clientSideRender=true", "gateway.existingSecret=voiceplane-app", *INFRA_SECRETS)
    render_error(base=base, message="set networkPolicy.apiServerCidrs")


def test_api_server_egress_rule_is_never_port_only() -> None:
    docs = render(base=GUARD_OFF)
    for name in ("voiceplane-gateway-egress", "voiceplane-operator-egress"):
        spec = find(docs, "NetworkPolicy", name)["spec"]
        for rule in spec["egress"]:
            assert rule.get("to"), (name, rule)
        assert not any(p.get("port") == 6443 for r in spec["egress"] for p in r.get("ports", [])), (
            name
        )


# ---------------------------------------------------------------- E4: Kubernetes version


def test_chart_requires_kubernetes_1_30() -> None:
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["kubeVersion"] == ">=1.30.0-0"
    render_error(args=("--kube-version", "1.29.0"), message="kubeVersion")
    render(args=("--kube-version", "1.30.0"))


# ---------------------------------------------------------------- E6: tenant quota JSON wiring


def test_tenant_quota_extensions_reach_the_gateway() -> None:
    gpu = "tenantDefaults.resourceQuota.hard.requests\\.nvidia\\.com/gpu=2"
    docs = render(args=("--set-string", gpu))
    quota = find(docs, "ResourceQuota", "voiceplane-tenant-quota")["spec"]["hard"]
    assert quota["requests.nvidia.com/gpu"] == "2"
    gw = env(container(docs, "voiceplane-gateway"))
    quota_val = gw["VOICEPLANE_TENANT_RESOURCE_QUOTA_JSON"]["value"]
    assert '"requests.nvidia.com/gpu":"2"' in quota_val
    assert '"count/voiceagents.voiceplane.io"' in quota_val


# ---------------------------------------------------------------- recordings on a durable store

PG = "gateway.databaseUrl=postgresql+asyncpg://vp:" + "x" * 32 + "@db.example:5432/vp"


def test_guard_rejects_recordings_on_a_per_pod_or_wiped_filesystem() -> None:
    # The default (SQLite on the gateway PVC, one replica) is durable: it passes (baseline).
    # External database: /data is an emptyDir, wiped on every restart.
    render_error(PG, message="stores recordings on an emptyDir")
    render_error(
        "gateway.persistence.enabled=false", message="stores recordings on an emptyDir"
    )  # fmt: skip
    # Several replicas: each one keeps only the recordings it received.
    render_error(PG, "gateway.replicas=2", message="keeps each recording on one replica only")
    # S3, or an explicit opt-out when recording is not used, render.
    s3 = ("gateway.recordingStorage.backend=s3", "gateway.recordingStorage.s3.bucket=rec")
    docs = render(PG, "gateway.replicas=2", *s3)
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_RECORDING_STORAGE_BACKEND"]["value"] == "s3"
    render(PG, "gateway.replicas=2", "gateway.recordingStorage.allowEphemeral=true")


def test_kind_enterprise_values_store_recordings_in_rustfs() -> None:
    enterprise = KIND_VALUES.parent / "values-kind-enterprise.yaml"
    docs = render(
        "gateway.auth.saml.idpX509Cert=MIIBfake",
        f"gateway.auth.oauth2.clientSecret={strong_secret()}",
        values_files=[KIND_VALUES, enterprise],
    )
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_RECORDING_STORAGE_BACKEND"]["value"] == "s3"
    assert gw["VOICEPLANE_RECORDING_S3_BUCKET"]["value"] == "voiceplane-recordings"
    endpoint = gw["VOICEPLANE_RECORDING_S3_ENDPOINT"]["value"]
    assert endpoint == "http://rustfs.voiceplane-test-deps.svc.cluster.local:9000"
    secret = gw["VOICEPLANE_RECORDING_S3_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]
    assert secret["name"] == "voiceplane-egress-s3-creds"
    # The gateway's SSRF guard must let it reach the private RustFS endpoint.
    assert (
        "rustfs.voiceplane-test-deps.svc.cluster.local"
        in gw["VOICEPLANE_ALLOWED_INTERNAL_HOSTS"]["value"]
    )


# ---------------------------------------------------------------- Redis persistence


def _redis_data_volume(docs: list[dict]) -> dict:
    spec = find(docs, "Deployment", "voiceplane-redis")["spec"]["template"]["spec"]
    return next(v for v in spec["volumes"] if v["name"] == "data")


def test_bundled_redis_always_runs_on_a_pvc_with_aof() -> None:
    # Redis holds logout/disable revocations, SAML replay caches and live-call routing: an
    # emptyDir would drop them whenever the pod is replaced.
    docs = render(
        "redis.persistence.size=5Gi",
        "redis.persistence.storageClass=fast-ssd",
    )
    pvc = find(docs, "PersistentVolumeClaim", "voiceplane-redis-data")
    assert pvc["spec"]["resources"]["requests"]["storage"] == "5Gi"
    assert pvc["spec"]["storageClassName"] == "fast-ssd"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert _redis_data_volume(docs) == {
        "name": "data",
        "persistentVolumeClaim": {"claimName": "voiceplane-redis-data"},
    }
    script = container(docs, "voiceplane-redis")["args"][0]
    assert "--dir /data --appendonly yes" in script


def test_bundled_redis_can_use_an_existing_claim() -> None:
    docs = render("redis.persistence.existingClaim=my-redis-pvc")
    assert not [
        d for d in docs if d["kind"] == "PersistentVolumeClaim" and "redis" in d["metadata"]["name"]
    ]
    assert _redis_data_volume(docs)["persistentVolumeClaim"] == {"claimName": "my-redis-pvc"}


def test_redis_persistence_cannot_be_turned_off() -> None:
    for value in ("false", "true"):
        render_error(
            f"redis.persistence.enabled={value}", message="redis.persistence.enabled was removed"
        )
