"""Helm chart regression tests for the 2026-11-24 security review (chart side).

Covers C2 (generated secrets, guards), H2 (per-namespace RBAC + admission policy),
H7/M4 (NetworkPolicy single source of truth), H10, H11, H3, M2, M3, M5, M6, M7, L9, L11
and the hardening nits.
"""

from __future__ import annotations

import json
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

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None, reason="helm binary not available in PATH"
)

KNOWN_DEFAULTS = (
    "admin123",
    "dev-insecure",
    "devkey",
    "secret-dev-livekit-key-at-least-32-chars",
    "changeme",
)
PRIVATE_EXCEPTS = {
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "127.0.0.0/8",
    "100.64.0.0/10",
    "0.0.0.0/8",
    "192.0.0.0/24",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
}


def _secret() -> str:
    return secrets.token_hex(24)


# helm template has no cluster access, so productionGuard only accepts it as a declared
# client-side (GitOps) render with the inputs that keep it safe and stable. Every render below
# starts from this baseline unless a test passes its own `base`.
PROD_ARGS: tuple[str, ...] = (
    "--set", "global.clientSideRender=true",
    "--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32",
    "--set", "gateway.existingSecret=pipecat-app",
    "--set", f"gateway.proxySharedSecret={_secret()}",
    "--set", f"livekit.apiKey=API{secrets.token_hex(8)}",
    "--set", f"livekit.apiSecret={_secret()}",
    "--set", f"redis.password={_secret()}",
    "--set", f"coturn.sharedSecret={_secret()}",
)  # fmt: skip
# Chart-generated secrets can only be observed offline with the guard off (a real install has
# cluster access and keeps them stable via lookup).
GENERATED_ARGS: tuple[str, ...] = (
    "--set", "global.productionGuard=false",
    "--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32",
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


# ---------------------------------------------------------------- C2: secure defaults


def test_default_render_generates_all_chart_secrets_without_published_defaults() -> None:
    res = _render("--set", "coturn.enabled=true", base=GENERATED_ARGS)
    for bad in KNOWN_DEFAULTS:
        assert bad not in res.stdout, bad
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    secret = _find(docs, "Secret", "pipecat-secrets")["stringData"]
    for key in (
        "jwtSecret",
        "sessionTokenSecret",
        "internalAuthSecret",
        "adminPassword",
        "proxySharedSecret",
        "redisPassword",
        "livekitApiSecret",
        "turnSharedSecret",
    ):
        assert len(secret[key]) == 48 and secret[key].isalnum(), key
    assert secret["livekitApiKey"].startswith("API")
    # Generated values are independent of each other.
    values = [secret[k] for k in ("jwtSecret", "sessionTokenSecret", "internalAuthSecret")]
    assert len(set(values)) == 3


def test_values_yaml_has_no_published_credentials_and_guard_on() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    assert values["global"]["productionGuard"] is True
    assert values["global"]["allowInsecureDefaults"] is False
    assert values["gateway"]["auth"]["adminPassword"] == ""
    assert values["gateway"]["auth"]["jwtSecret"] == ""
    assert values["gateway"]["sessionTokenSecret"] == ""
    assert values["gateway"]["internalAuthSecret"] == ""
    assert values["redis"]["password"] == ""
    assert values["livekit"]["apiKey"] == "" and values["livekit"]["apiSecret"] == ""
    assert values["coturn"]["sharedSecret"] == ""
    assert "password" not in values["coturn"] and "username" not in values["coturn"]


def test_production_guard_rejects_explicit_dev_defaults() -> None:
    _render()  # the baseline itself passes the guard
    for flag, message in (
        ("gateway.auth.adminPassword=admin123", "gateway.auth.adminPassword is a published"),
        (
            "gateway.auth.jwtSecret=dev-insecure-jwt-secret-change-in-prod",
            "gateway.auth.jwtSecret is a published",
        ),
        (
            "redis.password=dev-insecure-redis-password-change-in-prod",
            "redis.password is a published",
        ),
        (
            "livekit.apiSecret=secret-dev-livekit-key-at-least-32-chars",
            "livekit.apiSecret is a published",
        ),
        ("gateway.sessionTokenSecret=short", "gateway.sessionTokenSecret must be at least 32"),
    ):
        _fails("--set", flag, message=message)


def test_existing_secret_still_enforces_livekit_coturn_redis_guards() -> None:
    base = ("--set", "gateway.existingSecret=x")
    for flag, message in (
        ("livekit.apiSecret=secret-dev-livekit-key-at-least-32-chars", "livekit.apiSecret is a"),
        ("livekit.apiKey=devkey", "livekit.apiKey is a published"),
        ("redis.password=dev-insecure-redis-password-change-in-prod", "redis.password is a"),
    ):
        _fails(*base, "--set", flag, message=message)
    _fails(
        *base, "--set", "coturn.enabled=true", "--set", "coturn.sharedSecret=changeme",
        message="coturn.sharedSecret is a published",
    )  # fmt: skip
    _fails(
        *base, "--set", "coturn.enabled=true", "--set", "coturn.password=changeme",
        message="coturn.username/coturn.password",
    )  # fmt: skip


def test_existing_secret_render_keeps_infra_secret_and_app_keys_from_existing_secret() -> None:
    docs = _docs("--set", "gateway.existingSecret=x")
    secret = _find(docs, "Secret", "pipecat-secrets")["stringData"]
    assert "jwtSecret" not in secret and "adminPassword" not in secret
    assert {"livekitApiSecret", "redisPassword", "proxySharedSecret"} <= set(secret)
    env = _env(_container(docs, "pipecat-gateway"))
    assert env["PIPECAT_JWT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == "x"
    assert env["PIPECAT_LIVEKIT_API_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == (
        "pipecat-secrets"
    )
    # Admin password is required (not optional) whenever local auth is enabled.
    admin = env["PIPECAT_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert admin == {"name": "x", "key": "adminPassword"}


def test_all_consumers_read_credentials_from_secret_refs() -> None:
    docs = _docs(
        "--set", "coturn.enabled=true", "--set", "livekitSip.enabled=true",
        "--set", "livekitEgress.enabled=true",
    )  # fmt: skip
    secret = _find(docs, "Secret", "pipecat-secrets")["stringData"]
    rendered = yaml.safe_dump_all(d for d in docs if d["kind"] != "Secret")
    for key in ("livekitApiKey", "livekitApiSecret", "redisPassword", "turnSharedSecret"):
        assert secret[key] not in rendered, f"{key} rendered as a literal outside the Secret"

    gw = _env(_container(docs, "pipecat-gateway"))
    for name in (
        "PIPECAT_LIVEKIT_API_KEY",
        "PIPECAT_LIVEKIT_API_SECRET",
        "PIPECAT_TURN_SHARED_SECRET",
        "PIPECAT_PROXY_SHARED_SECRET",
    ):
        assert "secretKeyRef" in gw[name]["valueFrom"], name
    lk = _env(_container(docs, "pipecat-livekit"))
    assert lk["LIVEKIT_KEYS"]["value"] == "$(LIVEKIT_API_KEY): $(LIVEKIT_API_SECRET)"
    sip = _env(_container(docs, "pipecat-livekit-sip"))
    assert "$(LIVEKIT_API_SECRET)" in sip["SIP_CONFIG_BODY"]["value"]
    assert "$(REDIS_PASSWORD)" in sip["SIP_CONFIG_BODY"]["value"]
    egress = _env(_container(docs, "pipecat-livekit-egress"))
    assert "$(LIVEKIT_API_SECRET)" in egress["EGRESS_CONFIG_BODY"]["value"]
    redis = _container(docs, "pipecat-redis")
    assert "--requirepass" in redis["args"]


def test_auth_mode_and_oauth_default_role_are_validated() -> None:
    res = _render("--set", "gateway.auth.mode=enforce", check=False)
    assert res.returncode != 0 and "gateway.auth.mode" in res.stderr
    res = _render("--set", "gateway.auth.oauth2.defaultRole=system_admin", check=False)
    assert res.returncode != 0 and "defaultRole" in res.stderr


def test_services_default_to_cluster_ip_and_cookie_secure() -> None:
    docs = _docs()
    assert _find(docs, "Service", "pipecat-dashboard")["spec"]["type"] == "ClusterIP"
    assert _find(docs, "Service", "pipecat-livekit")["spec"]["type"] == "ClusterIP"
    env = _env(_container(docs, "pipecat-gateway"))
    assert env["PIPECAT_COOKIE_SECURE"]["value"] == "true"
    assert env["PIPECAT_TRUSTED_PROXIES"]["value"] == ""
    assert env["PIPECAT_ALLOW_INSECURE_DEFAULTS"]["value"] == "false"
    lk_cfg = _find(docs, "Secret", "pipecat-livekit-config")["stringData"]["livekit.yaml"]
    assert "enable_loopback_candidate: false" in lk_cfg
    assert "keys:" not in lk_cfg


# ---------------------------------------------------------------- H2: RBAC


def test_rbac_has_no_cluster_wide_tenant_mutation() -> None:
    docs = _docs()
    crbs = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ClusterRoleBinding"}
    assert set(crbs) == {"pipecat-gateway-cluster", "pipecat-operator-cluster"}
    roles = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ClusterRole"}

    def verbs(role: str, resource: str) -> set[str]:
        return {v for r in roles[role]["rules"] if resource in r["resources"] for v in r["verbs"]}

    gw = "pipecat-gateway-cluster"
    assert verbs(gw, "namespaces") == {"get", "list", "watch", "create"}
    assert verbs(gw, "pipecatagents") == {"get", "list", "watch"}
    assert verbs(gw, "rolebindings") == {"get", "list", "create"}
    assert verbs(gw, "networkpolicies") == {"get", "list"}
    assert verbs(gw, "secrets") == verbs(gw, "pods") == verbs(gw, "configmaps") == set()
    bind = next(r for r in roles[gw]["rules"] if "clusterroles" in r["resources"])
    assert bind["verbs"] == ["bind"]
    assert bind["resourceNames"] == ["pipecat-gateway-tenant", "pipecat-operator-tenant"]

    op = "pipecat-operator-cluster"
    assert verbs(op, "pods") == {"get", "list", "watch"}
    assert verbs("pipecat-operator-tenant", "pods") == {"create", "patch", "delete"}
    assert verbs("pipecat-gateway-tenant", "secrets") == {
        "get", "list", "create", "update", "delete",
    }  # fmt: skip
    # E4: the gateway reads, creates and replaces the isolation policy (k8s_client
    # ensure_project_network_policy); it has no patch/delete on it. Pods: state labels via patch.
    assert verbs("pipecat-gateway-tenant", "networkpolicies") == {"get", "create", "update"}
    assert verbs("pipecat-gateway-tenant", "resourcequotas") == {"get", "create", "update"}
    assert verbs("pipecat-gateway-tenant", "pods") == {"get", "list", "watch", "patch"}

    rbs = {
        (d["metadata"]["namespace"], d["roleRef"]["name"]): d
        for d in docs
        if d["kind"] == "RoleBinding"
    }
    assert ("pipecat-agents", "pipecat-gateway-tenant") in rbs
    assert ("pipecat-agents", "pipecat-operator-tenant") in rbs
    sub = rbs[("pipecat-agents", "pipecat-operator-tenant")]["subjects"][0]
    assert sub == {
        "kind": "ServiceAccount",
        "name": "pipecat-operator",
        "namespace": "pipecat-system",
    }


def test_validating_admission_policy_scopes_gateway() -> None:
    docs = _docs()
    vap = _find(docs, "ValidatingAdmissionPolicy", "pipecat-gateway-tenant-scope")
    assert vap["apiVersion"] == "admissionregistration.k8s.io/v1"
    cond = vap["spec"]["matchConditions"][0]["expression"]
    assert "system:serviceaccount:pipecat-system:pipecat-gateway" in cond
    exprs = " ".join(v["expression"] for v in vap["spec"]["validations"])
    assert 'namespaceObject.metadata.labels["pipecat.ai/tenant"] == "true"' in exprs
    assert 'object.metadata.labels["pipecat.ai/tenant"] == "true"' in exprs
    assert "pipecat-gateway-tenant" in exprs and "pipecat-operator-tenant" in exprs
    binding = _find(docs, "ValidatingAdmissionPolicyBinding", "pipecat-gateway-tenant-scope")
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert not [
        d for d in _docs("--set", "rbac.admissionPolicy.enabled=false", base=GENERATED_ARGS)
        if d["kind"].startswith("ValidatingAdmissionPolicy")
    ]  # fmt: skip
    _fails("--set", "rbac.admissionPolicy.enabled=false", message="rbac.admissionPolicy")


def test_agents_namespace_labels_and_gateway_rbac_env() -> None:
    docs = _docs()
    labels = _find(docs, "Namespace", "pipecat-agents")["metadata"]["labels"]
    assert labels["pipecat.ai/tenant"] == "true"
    for mode in ("enforce", "audit", "warn"):
        assert labels[f"pod-security.kubernetes.io/{mode}"] == "restricted"
    env = _env(_container(docs, "pipecat-gateway"))
    assert env["PIPECAT_CONTROL_PLANE_NAMESPACE"]["value"] == "pipecat-system"
    assert env["PIPECAT_GATEWAY_SERVICE_ACCOUNT"]["value"] == "pipecat-gateway"
    assert env["PIPECAT_OPERATOR_SERVICE_ACCOUNT"]["value"] == "pipecat-operator"
    assert env["PIPECAT_GATEWAY_TENANT_CLUSTERROLE"]["value"] == "pipecat-gateway-tenant"
    assert env["PIPECAT_OPERATOR_TENANT_CLUSTERROLE"]["value"] == "pipecat-operator-tenant"


# ---------------------------------------------------------------- M2: quotas


def test_tenant_quota_and_limit_range_match_gateway_env() -> None:
    docs = _docs()
    quota = _find(docs, "ResourceQuota", "pipecat-tenant-quota")
    limits = _find(docs, "LimitRange", "pipecat-tenant-limits")
    assert quota["metadata"]["namespace"] == "pipecat-agents"
    env = _env(_container(docs, "pipecat-gateway"))
    assert json.loads(env["PIPECAT_TENANT_RESOURCE_QUOTA_JSON"]["value"]) == quota["spec"]["hard"]
    assert json.loads(env["PIPECAT_TENANT_LIMIT_RANGE_JSON"]["value"]) == limits["spec"]["limits"]
    hard = quota["spec"]["hard"]
    assert "requests.cpu" in hard
    # E6: disk, GPUs and PipecatAgent objects are bounded per tenant namespace.
    assert hard["requests.ephemeral-storage"] and hard["limits.ephemeral-storage"]
    assert hard["requests.nvidia.com/gpu"] == "0"
    assert hard["count/pipecatagents.pipecat.ai"]
    container_limit = next(i for i in limits["spec"]["limits"] if i["type"] == "Container")
    assert container_limit["default"] and container_limit["defaultRequest"]
    for section in ("default", "defaultRequest", "max"):
        assert container_limit[section]["ephemeral-storage"], section
    for name in ("pipecat-livekit", "pipecat-gateway", "pipecat-operator", "pipecat-redis"):
        assert _container(docs, name)["resources"]["limits"], name


# ---------------------------------------------------------------- H7/M4: NetworkPolicy


def test_agent_network_policy_is_single_source_of_truth() -> None:
    docs = _docs("--set", "coturn.enabled=true", "--set", "livekitSip.enabled=true")
    np = _find(docs, "NetworkPolicy", "pipecat-agents-isolation")
    env = _env(_container(docs, "pipecat-gateway"))
    assert json.loads(env["PIPECAT_AGENT_NETWORK_POLICY_SPEC_JSON"]["value"]) == np["spec"]
    op_env = _env(_container(docs, "pipecat-operator"))
    assert op_env["PIPECAT_REQUIRE_NETWORK_POLICY"]["value"] == "true"


def test_agent_network_policy_contents() -> None:
    docs = _docs(
        "--set", "coturn.enabled=true", "--set", "networkPolicy.extraDeniedCidrs[0]=203.0.113.7/32",
    )  # fmt: skip
    spec = _find(docs, "NetworkPolicy", "pipecat-agents-isolation")["spec"]

    # Ingress only from gateway pods on the runner port.
    (ingress,) = spec["ingress"]
    assert ingress["from"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == (
        "gateway"
    )
    assert ingress["ports"] == [{"protocol": "TCP", "port": 8080}]

    egress = spec["egress"]
    # DNS only to kube-dns pods.
    dns = next(r for r in egress if any(p["port"] == 53 for p in r.get("ports", [])))
    peer = dns["to"][0]
    assert peer["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "kube-system"
    }
    assert peer["podSelector"]["matchLabels"] == {"k8s-app": "kube-dns"}

    # Every rule has an explicit destination; control-plane rules have explicit ports.
    for rule in egress:
        assert rule.get("to"), rule
        if "podSelector" in rule["to"][0]:
            assert rule.get("ports"), rule

    by_component = {
        r["to"][0]["podSelector"]["matchLabels"].get("app.kubernetes.io/component"): r
        for r in egress
        if "podSelector" in r["to"][0]
    }
    assert by_component["gateway"]["ports"] == [{"protocol": "TCP", "port": 8000}]
    lk_ports = by_component["livekit"]["ports"]
    assert {"protocol": "UDP", "port": 50000, "endPort": 50020} in lk_ports
    turn_ports = by_component["coturn"]["ports"]
    assert {"protocol": "UDP", "port": 49152, "endPort": 65535} in turn_ports

    internet = next(r for r in egress if r["to"][0].get("ipBlock", {}).get("cidr") == "0.0.0.0/0")
    excepts = set(internet["to"][0]["ipBlock"]["except"])
    assert PRIVATE_EXCEPTS | {"203.0.113.7/32"} <= excepts


def test_gateway_and_operator_default_deny_egress() -> None:
    docs = _docs("--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32")
    gw = _find(docs, "NetworkPolicy", "pipecat-gateway-egress")["spec"]
    op = _find(docs, "NetworkPolicy", "pipecat-operator-egress")["spec"]
    for spec in (gw, op):
        assert spec["policyTypes"] == ["Egress"]
        api = next(
            r for r in spec["egress"]
            if any(p.get("port") == 6443 for p in r.get("ports", []))
        )  # fmt: skip
        assert api["to"] == [{"ipBlock": {"cidr": "172.18.0.2/32"}}]
        assert {p["port"] for p in api["ports"]} == {443, 6443}
    # Gateway reaches tenant agents only on the runner port.
    tenant = next(
        r for r in gw["egress"]
        if r.get("to") and "namespaceSelector" in r["to"][0]
        and r["to"][0]["namespaceSelector"]["matchLabels"].get("pipecat.ai/tenant") == "true"
    )  # fmt: skip
    assert tenant["ports"] == [{"protocol": "TCP", "port": 8080}]
    internet = next(
        r for r in gw["egress"] if r.get("to") and "ipBlock" in r["to"][0]
        and r["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0"
    )  # fmt: skip
    assert set(internet["to"][0]["ipBlock"]["except"]) >= PRIVATE_EXCEPTS
    # Operator has no internet egress.
    assert not any(
        r.get("to") and r["to"][0].get("ipBlock", {}).get("cidr") == "0.0.0.0/0"
        for r in op["egress"]
    )


# ---------------------------------------------------------------- H11: persistence


def test_gateway_sqlite_on_pvc_with_recreate_and_read_only_root() -> None:
    docs = _docs()
    pvc = _find(docs, "PersistentVolumeClaim", "pipecat-gateway-data")
    assert pvc["spec"]["resources"]["requests"]["storage"] == "1Gi"
    dep = _find(docs, "Deployment", "pipecat-gateway")
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
    container = dep["spec"]["template"]["spec"]["containers"][0]
    env = _env(container)
    assert env["PIPECAT_DATABASE_URL"]["value"] == "sqlite+aiosqlite:////data/pipecat.db"
    mounts = {m["mountPath"] for m in container["volumeMounts"]}
    assert {"/data", "/tmp"} <= mounts
    for name in ("pipecat-gateway", "pipecat-operator", "pipecat-redis"):
        assert _container(docs, name)["securityContext"]["readOnlyRootFilesystem"] is True, name


def test_sqlite_with_multiple_replicas_fails_and_external_db_uses_secret() -> None:
    res = _render("--set", "gateway.replicas=2", check=False)
    assert res.returncode != 0 and "SQLite" in res.stderr
    docs = _docs(
        "--set", "gateway.replicas=2",
        "--set", "gateway.databaseUrl=postgresql+asyncpg://u:p@db:5432/pipecat",
    )  # fmt: skip
    dep = _find(docs, "Deployment", "pipecat-gateway")
    assert dep["spec"]["replicas"] == 2
    env = _env(dep["spec"]["template"]["spec"]["containers"][0])
    assert env["PIPECAT_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["key"] == "databaseUrl"
    assert not [d for d in docs if d["kind"] == "PersistentVolumeClaim"]


# ---------------------------------------------------------------- H3: OAuth


def test_oauth_requires_domain_or_group_map_unless_open_registration() -> None:
    res = _render("--set", "gateway.auth.oauth2.enabled=true", check=False)
    assert res.returncode != 0 and "allowOpenRegistration" in res.stderr
    _render(
        "--set", "gateway.auth.oauth2.enabled=true",
        "--set", "gateway.auth.oauth2.allowedDomains=example.com",
    )  # fmt: skip
    docs = _docs(
        "--set", "gateway.auth.oauth2.enabled=true",
        "--set", "gateway.auth.oauth2.allowOpenRegistration=true",
        "--set", "gateway.auth.oauth2.adminEmails=root@example.com",
    )  # fmt: skip
    env = _env(_container(docs, "pipecat-gateway"))
    assert env["PIPECAT_OAUTH2_DEFAULT_ROLE"]["value"] == "viewer"
    assert env["PIPECAT_OAUTH2_ALLOW_OPEN_REGISTRATION"]["value"] == "true"
    assert env["PIPECAT_OAUTH2_ADMIN_EMAILS"]["value"] == "root@example.com"


# ---------------------------------------------------------------- M3 / L11: operator env


def test_operator_internal_secret_required_and_allowlists() -> None:
    docs = _docs(
        "--set", "agents.allowedServiceAccounts={bot-a,bot-b}",
        "--set", "agents.allowedTolerationKeys={gpu}",
    )  # fmt: skip
    env = _env(_container(docs, "pipecat-operator"))
    ref = env["PIPECAT_INTERNAL_AUTH_SECRET"]["valueFrom"]["secretKeyRef"]
    assert "optional" not in ref
    assert env["PIPECAT_ALLOWED_AGENT_SERVICE_ACCOUNTS"]["value"] == "bot-a,bot-b"
    assert env["PIPECAT_ALLOWED_TOLERATION_KEYS"]["value"] == "gpu"
    assert env["PIPECAT_ALLOWED_NODE_SELECTOR_KEYS"]["value"] == ""
    assert env["PIPECAT_FORCE_IMAGE_PULL_ALWAYS"]["value"] == "true"
    assert "PIPECAT_ALLOW_CUSTOM_SERVICE_ACCOUNTS" not in env


# ---------------------------------------------------------------- M5: coturn


def test_coturn_uses_rest_auth_secret_and_denies_internal_ranges() -> None:
    docs = _docs(
        "--set", "coturn.enabled=true", "--set", "coturn.allowClusterPeers=true",
        "--set", "coturn.allowedPeerCidrs={10.244.0.0/16}",
    )  # fmt: skip
    conf = _find(docs, "Secret", "pipecat-coturn-config")["stringData"]["turnserver.conf"]
    assert "use-auth-secret" in conf
    assert "lt-cred-mech" not in conf and "user=" not in conf
    for deny in (
        "denied-peer-ip=10.0.0.0-10.255.255.255",
        "denied-peer-ip=100.64.0.0-100.127.255.255",
        "denied-peer-ip=192.0.0.0-192.0.0.255",
        "denied-peer-ip=198.18.0.0-198.19.255.255",
        "denied-peer-ip=0.0.0.0-0.255.255.255",
        "denied-peer-ip=::ffff:0.0.0.0-::ffff:255.255.255.255",
        "denied-peer-ip=64:ff9b::-64:ff9b::ffff:ffff",
    ):
        assert deny in conf
    assert "allowed-peer-ip=10.244.0.0-10.244.255.255" in conf
    assert "user-quota=" in conf and "total-quota=" in conf and "no-tcp-relay" in conf
    coturn = _container(docs, "pipecat-coturn")
    assert "-n" not in coturn["args"]  # -n would make turnserver ignore the config file
    assert "--static-auth-secret=$(TURN_SHARED_SECRET)" in coturn["args"]
    env = _env(_container(docs, "pipecat-gateway"))
    assert env["PIPECAT_TURN_SHARED_SECRET"]["valueFrom"]["secretKeyRef"]["key"] == (
        "turnSharedSecret"
    )
    assert env["PIPECAT_INTERNAL_TURN_URLS"]["value"].startswith("turn:pipecat-coturn.")
    assert env["PIPECAT_TURN_CREDENTIAL_TTL_SECONDS"]["value"] == "3600"
    assert "turn:" not in env["PIPECAT_ICE_SERVERS_JSON"]["value"]


# ---------------------------------------------------------------- M6: metrics


def test_gateway_metrics_on_separate_unrouted_port() -> None:
    docs = _docs("--set", "observability.serviceMonitor.enabled=true")
    container = _container(docs, "pipecat-gateway")
    assert {"name": "metrics", "containerPort": 9090} in container["ports"]
    assert _env(container)["PIPECAT_METRICS_PORT"]["value"] == "9090"
    metrics_svc = _find(docs, "Service", "pipecat-gateway-metrics")
    assert metrics_svc["spec"]["type"] == "ClusterIP"
    assert metrics_svc["spec"]["ports"][0]["name"] == "metrics"
    public_ports = _find(docs, "Service", "pipecat-gateway")["spec"]["ports"]
    assert [p["name"] for p in public_ports] == ["http"]
    sm = _find(docs, "ServiceMonitor", "pipecat-metrics")
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["metrics"]


# ---------------------------------------------------------------- M7: proxy secret


def test_dashboard_and_gateway_share_proxy_secret() -> None:
    docs = _docs()
    dash = _env(_container(docs, "pipecat-dashboard"))
    gw = _env(_container(docs, "pipecat-gateway"))
    for env in (dash, gw):
        assert env["PIPECAT_PROXY_SHARED_SECRET"]["valueFrom"]["secretKeyRef"] == {
            "name": "pipecat-secrets",
            "key": "proxySharedSecret",
        }
    assert dash["PIPECAT_CSP_CONNECT_SRC"]["value"] == "ws://localhost:7880"


# ---------------------------------------------------------------- images / kind


def test_image_digest_pinning() -> None:
    digest = "sha256:" + "a" * 64
    app_version = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text())["appVersion"]
    docs = _docs(
        "--set", f"gateway.image.digest={digest}", "--set", f"livekit.imageDigest={digest}",
    )  # fmt: skip
    assert _container(docs, "pipecat-gateway")["image"] == (
        f"ghcr.io/d-nyamkhuu/pipecat-k8s/gateway@{digest}"
    )
    assert _container(docs, "pipecat-livekit")["image"].endswith(f"@{digest}")
    assert _container(docs, "pipecat-operator")["image"] == (
        f"ghcr.io/d-nyamkhuu/pipecat-k8s/operator:{app_version}"
    )


def test_kind_values_render_with_node_ports_and_no_bridge_exception() -> None:
    docs = _docs("-f", str(KIND_VALUES))
    dash = _find(docs, "Service", "pipecat-dashboard")["spec"]
    assert dash["type"] == "NodePort" and dash["ports"][0]["nodePort"] == 30080
    lk = _find(docs, "Service", "pipecat-livekit")["spec"]
    assert lk["type"] == "NodePort"
    np = _find(docs, "NetworkPolicy", "pipecat-agents-isolation")["spec"]
    cidrs = [r["to"][0]["ipBlock"]["cidr"] for r in np["egress"] if "ipBlock" in r["to"][0]]
    assert cidrs == ["0.0.0.0/0"]
    op_env = _env(_container(docs, "pipecat-operator"))
    assert op_env["PIPECAT_FORCE_IMAGE_PULL_ALWAYS"]["value"] == "false"


def test_kind_port_mappings_bind_loopback_only() -> None:
    cfg = yaml.safe_load((ROOT / "deploy" / "kind" / "kind-config.yaml").read_text())
    mappings = [m for n in cfg["nodes"] for m in n.get("extraPortMappings", [])]
    assert mappings and all(m["listenAddress"] == "127.0.0.1" for m in mappings)
    kind_up = (ROOT / "deploy" / "kind" / "scripts" / "kind-up.sh").read_text()
    assert "values-kind.yaml" in kind_up and "adminPassword" in kind_up


def test_python_images_runtime_user_cannot_write_code() -> None:
    for rel in (
        "packages/gateway/Dockerfile",
        "packages/operator/Dockerfile",
        "packages/runner/Dockerfile.base",
        "examples/livekit-agent/Dockerfile",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "--chown=10001" not in text, rel
        assert "USER 10001:10001" in text, rel
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for entry in ("**/.venv", "**/node_modules", ".git", "**/*.db", "**/.env", "**/__pycache__"):
        assert entry in ignore, entry
