"""Helm chart security tests.

Covers generated secrets and guards, per-namespace RBAC and the admission policy, the
NetworkPolicy single source of truth, persistence, OAuth, quotas, operator env, coturn,
metrics, the proxy secret, release-namespace policies and other hardening.
"""

from __future__ import annotations

import json
import re

import yaml
from helm_render import (
    API_CIDR,
    APP_VERSION,
    CHART_DIR,
    GUARD_OFF,
    KIND_VALUES,
    ROOT,
    container,
    find,
    helm_template,
    render,
    render_error,
    requires_helm,
    secret_data,
    strong_secret,
)
from helm_render import (
    env as env_of,
)

pytestmark = requires_helm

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
# Renders start from helm_render.CLIENT_SIDE (a declared client-side render), which leaves
# coturn.sharedSecret unset; enable coturn with this.
COTURN = ("coturn.enabled=true", f"coturn.sharedSecret={strong_secret()}")
# Chart-generated secrets can only be observed offline with the guard off (a real install has
# cluster access and keeps them stable via lookup).
GENERATED = (*GUARD_OFF, *API_CIDR)


# ---------------------------------------------------------------- secure defaults


def test_default_render_generates_all_chart_secrets_without_published_defaults() -> None:
    res = helm_template("coturn.enabled=true", base=GENERATED)  # turnSharedSecret generated
    for bad in KNOWN_DEFAULTS:
        assert bad not in res.stdout, bad
    docs = [d for d in yaml.safe_load_all(res.stdout) if d]
    secret = secret_data(docs, "voiceplane-secrets")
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
    # The API key is an identifier the livekit-server webhook config needs as a literal.
    assert secret["livekitApiKey"] == "voiceplane"
    # Generated values are independent of each other.
    values = [secret[k] for k in ("jwtSecret", "sessionTokenSecret", "internalAuthSecret")]
    assert len(set(values)) == 3


def test_values_yaml_has_no_published_credentials_and_guard_on() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    assert values["platform"]["productionGuard"] is True
    assert values["platform"]["allowInsecureDefaults"] is False
    assert values["gateway"]["auth"]["adminPassword"] == ""
    assert values["gateway"]["auth"]["jwtSecret"] == ""
    assert values["gateway"]["sessionTokenSecret"] == ""
    assert values["gateway"]["internalAuthSecret"] == ""
    assert values["redis"]["password"] == ""
    assert values["livekit"]["apiKey"] == "" and values["livekit"]["apiSecret"] == ""
    assert values["coturn"]["sharedSecret"] == ""
    assert "password" not in values["coturn"] and "username" not in values["coturn"]


def test_production_guard_rejects_explicit_dev_defaults() -> None:
    # The baseline sets gateway.existingSecret, so this also shows the infrastructure (LiveKit,
    # Redis, coturn) checks still apply when the application keys come from an existing Secret.
    helm_template()  # the baseline itself passes the guard
    coturn = "coturn.enabled=true"
    for *flags, message in (
        ("gateway.auth.adminPassword=admin123", "gateway.auth.adminPassword is a published"),
        ("livekit.apiKey=devkey", "livekit.apiKey (or livekit-server.livekit.webhook.api_key"),
        ("livekit-server.livekit.webhook.api_key=devkey", "is a published development default"),
        (coturn, "coturn.sharedSecret=changeme", "coturn.sharedSecret is a published"),
        (coturn, COTURN[1], "coturn.password=changeme", "coturn.password is no longer supported"),
        (
            "gateway.auth.jwtSecret=dev-insecure-jwt-secret-change-in-prod",
            "gateway.auth.jwtSecret is a published",
        ),
        (
            "redis.password=dev-insecure-redis-password-change-in-prod",
            "redis.password (or the livekit-server / egress redis.password) is a published",
        ),
        (
            "livekit.apiSecret=secret-dev-livekit-key-at-least-32-chars",
            "productionGuard: livekit.apiSecret (or egress.egress.api_secret) is a published",
        ),
        ("gateway.sessionTokenSecret=short", "gateway.sessionTokenSecret must be at least 32"),
    ):
        render_error(*flags, message=message)


def test_existing_secret_render_keeps_infra_secret_and_app_keys_from_existing_secret() -> None:
    docs = render("gateway.existingSecret=x")
    secret = secret_data(docs, "voiceplane-secrets")
    assert "jwtSecret" not in secret and "adminPassword" not in secret
    assert {"livekitApiSecret", "redisPassword"} <= set(secret)
    assert "proxySharedSecret" not in secret  # it comes from gateway.existingSecret too
    proxy = env_of(container(docs, "voiceplane-gateway"))["VOICEPLANE_PROXY_SHARED_SECRET"]
    assert proxy["valueFrom"]["secretKeyRef"] == {"name": "x", "key": "proxySharedSecret"}
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_JWT_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == "x"
    assert env["VOICEPLANE_LIVEKIT_API_SECRET"]["valueFrom"]["secretKeyRef"]["name"] == (
        "voiceplane-secrets"
    )
    # Admin password is required (not optional) whenever local auth is enabled.
    admin = env["VOICEPLANE_ADMIN_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert admin == {"name": "x", "key": "adminPassword"}


def _media_literals(redis_pw: str, lk_secret: str) -> tuple[str, ...]:
    """SIP + egress on: livekit-server and egress take the Redis block / API secret literally."""
    return (
        "sip.enabled=true", "egress.enabled=true",
        f"livekit.apiSecret={lk_secret}", f"redis.password={redis_pw}",
        f"egress.egress.api_secret={lk_secret}",
        "egress.egress.redis.address=voiceplane-valkey:6379",
        f"egress.egress.redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
    )  # fmt: skip


def test_all_consumers_read_credentials_from_secret_refs() -> None:
    redis_pw, lk_secret = strong_secret(), strong_secret()
    docs = render(*COTURN, *_media_literals(redis_pw, lk_secret))
    secret = secret_data(docs, "voiceplane-secrets")
    assert secret["redisPassword"] == redis_pw and secret["livekitApiSecret"] == lk_secret
    # The official livekit-server / egress charts render their whole config into a ConfigMap,
    # so the literals they need land there (the documented trade-off) and nowhere else.
    plain_ok = {("ConfigMap", "voiceplane-livekit-server"), ("ConfigMap", "voiceplane-egress")}
    for d in docs:
        if d["kind"] == "Secret" or (d["kind"], d["metadata"]["name"]) in plain_ok:
            continue
        rendered = yaml.safe_dump(d)
        for key in ("livekitApiSecret", "redisPassword", "turnSharedSecret"):
            assert secret[key] not in rendered, (key, d["kind"], d["metadata"]["name"])
    lk_cfg = yaml.safe_load(
        find(docs, "ConfigMap", "voiceplane-livekit-server")["data"]["config.yaml"]
    )
    assert lk_secret not in yaml.safe_dump(lk_cfg)  # the API secret only in the key file

    gw = env_of(container(docs, "voiceplane-gateway"))
    for name in (
        "VOICEPLANE_LIVEKIT_API_KEY",
        "VOICEPLANE_LIVEKIT_API_SECRET",
        "VOICEPLANE_TURN_SHARED_SECRET",
        "VOICEPLANE_PROXY_SHARED_SECRET",
    ):
        assert "secretKeyRef" in gw[name]["valueFrom"], name
    # livekit-server reads its keys from the chart's key-file Secret, mounted read-only.
    keys = secret_data(docs, "voiceplane-livekit-keys")
    assert yaml.safe_load(keys["keys.yaml"]) == {"voiceplane": lk_secret}
    assert lk_cfg["key_file"] == "keys.yaml" and not lk_cfg.get("keys")
    spec = find(docs, "Deployment", "voiceplane-livekit-server")["spec"]["template"]["spec"]
    assert {"name": "keys-volume", "secret": {"secretName": "voiceplane-livekit-keys",
            "defaultMode": 0o600}} in spec["volumes"]  # fmt: skip
    # SIP stays bundled: it reads the API secret from Secret-backed env, and its config body
    # holds only the $(REDIS_PASSWORD) reference the kubelet expands.
    sip = env_of(container(docs, "voiceplane-livekit-sip"))
    body = yaml.safe_load(sip["SIP_CONFIG_BODY"]["value"])
    assert "api_secret" not in body and "secretKeyRef" in sip["LIVEKIT_API_SECRET"]["valueFrom"]
    assert body["redis"]["password"] == "$(REDIS_PASSWORD)"
    # Valkey reads its password from the mounted auth Secret, never from argv or env.
    valkey = container(docs, "voiceplane-valkey")
    assert redis_pw not in yaml.safe_dump(valkey)
    assert "redisAuthConf" not in secret


def test_auth_mode_and_sso_default_roles_are_validated() -> None:
    render_error("gateway.auth.mode=enforce", message="gateway.auth.mode must be")
    for field in ("oauth2", "saml", "scim"):
        render_error(
            f"gateway.auth.{field}.defaultRole=system_admin",
            message=f"gateway.auth.{field}.defaultRole must be",
        )


def test_services_default_to_cluster_ip_and_cookie_secure() -> None:
    docs = render()
    assert find(docs, "Service", "voiceplane-dashboard")["spec"]["type"] == "ClusterIP"
    assert find(docs, "Service", "voiceplane-livekit-server")["spec"].get("type", "ClusterIP") == (
        "ClusterIP"
    )
    # The NodePort / LoadBalancer exposure Service is only rendered on request.
    assert not [
        d for d in docs if d["kind"] == "Service" and d["metadata"]["name"] == "voiceplane-livekit"
    ]
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_COOKIE_SECURE"]["value"] == "true"
    assert env["VOICEPLANE_TRUSTED_PROXIES"]["value"] == ""
    assert env["VOICEPLANE_ALLOW_INSECURE_DEFAULTS"]["value"] == "false"
    lk_cfg = find(docs, "ConfigMap", "voiceplane-livekit-server")["data"]["config.yaml"]
    assert "enable_loopback_candidate: false" in lk_cfg


# ---------------------------------------------------------------- RBAC


def test_rbac_has_no_cluster_wide_tenant_mutation() -> None:
    docs = render()
    crbs = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ClusterRoleBinding"}
    assert set(crbs) == {
        "voiceplane-voiceplane-system-gateway-cluster",
        "voiceplane-voiceplane-system-operator-cluster",
    }
    roles = {d["metadata"]["name"]: d for d in docs if d["kind"] == "ClusterRole"}

    def verbs(role: str, resource: str) -> set[str]:
        return {v for r in roles[role]["rules"] if resource in r["resources"] for v in r["verbs"]}

    gw = "voiceplane-voiceplane-system-gateway-cluster"
    # delete: removing an organization removes its namespace (the admission policy limits it).
    assert verbs(gw, "namespaces") == {"get", "list", "watch", "create", "delete"}
    assert verbs(gw, "voiceagents") == {"get", "list", "watch"}
    assert verbs(gw, "rolebindings") == {"get", "list", "create"}
    assert verbs(gw, "networkpolicies") == {"get", "list"}
    assert verbs(gw, "secrets") == verbs(gw, "configmaps") == set()
    # No cluster-wide pod access at all: the warm-pool cache watches pods one namespace at a
    # time through the tenant Role below (a label selector does not limit what RBAC grants).
    assert verbs(gw, "pods") == set()
    assert not any("*" in r["resources"] for r in roles[gw]["rules"])
    bind = next(r for r in roles[gw]["rules"] if "clusterroles" in r["resources"])
    assert bind["verbs"] == ["bind"]
    assert bind["resourceNames"] == [
        "voiceplane-voiceplane-system-gateway-tenant",
        "voiceplane-voiceplane-system-operator-tenant",
    ]

    op = "voiceplane-voiceplane-system-operator-cluster"
    assert verbs(op, "pods") == {"get", "list", "watch"}
    assert verbs("voiceplane-voiceplane-system-operator-tenant", "pods") == {
        "create",
        "patch",
        "delete",
    }
    assert verbs("voiceplane-voiceplane-system-gateway-tenant", "secrets") == {
        "get", "list", "create", "update", "delete",
    }  # fmt: skip
    # The gateway reads, creates and replaces the isolation policy (k8s_client
    # ensure_project_network_policy); it has no patch/delete on it. Pods: state labels via patch.
    assert verbs("voiceplane-voiceplane-system-gateway-tenant", "networkpolicies") == {
        "get",
        "create",
        "update",
    }
    assert verbs("voiceplane-voiceplane-system-gateway-tenant", "poddisruptionbudgets") == {
        "get",
        "create",
        "update",
    }
    assert verbs("voiceplane-voiceplane-system-gateway-tenant", "resourcequotas") == {
        "get",
        "create",
        "update",
    }
    assert verbs("voiceplane-voiceplane-system-gateway-tenant", "pods") == {
        "get",
        "list",
        "watch",
        "patch",
    }

    rbs = {
        (d["metadata"]["namespace"], d["roleRef"]["name"]): d
        for d in docs
        if d["kind"] == "RoleBinding"
    }
    assert ("voiceplane-agents", "voiceplane-voiceplane-system-gateway-tenant") in rbs
    assert ("voiceplane-agents", "voiceplane-voiceplane-system-operator-tenant") in rbs
    sub = rbs[("voiceplane-agents", "voiceplane-voiceplane-system-operator-tenant")]["subjects"][0]
    assert sub == {
        "kind": "ServiceAccount",
        "name": "voiceplane-operator",
        "namespace": "voiceplane-system",
    }


def test_validating_admission_policy_scopes_gateway() -> None:
    docs = render()
    vap = find(
        docs, "ValidatingAdmissionPolicy", "voiceplane-voiceplane-system-gateway-tenant-scope"
    )
    assert vap["apiVersion"] == "admissionregistration.k8s.io/v1"
    cond = vap["spec"]["matchConditions"][0]["expression"]
    assert "system:serviceaccount:voiceplane-system:voiceplane-gateway" in cond
    exprs = " ".join(v["expression"] for v in vap["spec"]["validations"])
    assert 'namespaceObject.metadata.labels["voiceplane.io/tenant"] == "true"' in exprs
    assert 'object.metadata.labels["voiceplane.io/tenant"] == "true"' in exprs
    assert (
        "voiceplane-voiceplane-system-gateway-tenant" in exprs
        and "voiceplane-voiceplane-system-operator-tenant" in exprs
    )
    # Namespace deletion: only ones the gateway created, never the release/agents namespace.
    ns_rule = next(
        r
        for r in vap["spec"]["matchConstraints"]["resourceRules"]
        if "namespaces" in r["resources"]
    )
    assert "DELETE" in ns_rule["operations"]
    delete_rule = next(
        v["expression"]
        for v in vap["spec"]["validations"]
        if 'request.operation != "DELETE"' in v["expression"]
    )
    assert 'oldObject.metadata.labels["voiceplane.io/tenant"] == "true"' in delete_rule
    assert (
        'oldObject.metadata.labels["app.kubernetes.io/managed-by"] == "voiceplane-operator"'
        in delete_rule
    )
    assert 'oldObject.metadata.name != "voiceplane-system"' in delete_rule
    assert 'oldObject.metadata.name != "voiceplane-agents"' in delete_rule
    # The create-time label check must not run on DELETE (object is null there).
    create_rule = next(
        v["expression"]
        for v in vap["spec"]["validations"]
        if 'object.metadata.labels["voiceplane.io/tenant"]' in v["expression"]
        and "namespaceObject" not in v["expression"]
        and "oldObject" not in v["expression"]
    )
    assert 'request.operation == "DELETE"' in create_rule
    binding = find(
        docs,
        "ValidatingAdmissionPolicyBinding",
        "voiceplane-voiceplane-system-gateway-tenant-scope",
    )
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert not [
        d for d in render("rbac.admissionPolicy.enabled=false", base=GENERATED)
        if d["kind"].startswith("ValidatingAdmissionPolicy")
    ]  # fmt: skip


def test_agents_namespace_labels_and_gateway_rbac_env() -> None:
    docs = render()
    labels = find(docs, "Namespace", "voiceplane-agents")["metadata"]["labels"]
    assert labels["voiceplane.io/tenant"] == "true"
    for mode in ("enforce", "audit", "warn"):
        assert labels[f"pod-security.kubernetes.io/{mode}"] == "restricted"
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_CONTROL_PLANE_NAMESPACE"]["value"] == "voiceplane-system"
    assert env["VOICEPLANE_GATEWAY_SERVICE_ACCOUNT"]["value"] == "voiceplane-gateway"
    assert env["VOICEPLANE_OPERATOR_SERVICE_ACCOUNT"]["value"] == "voiceplane-operator"
    assert (
        env["VOICEPLANE_GATEWAY_TENANT_CLUSTERROLE"]["value"]
        == "voiceplane-voiceplane-system-gateway-tenant"
    )
    assert (
        env["VOICEPLANE_OPERATOR_TENANT_CLUSTERROLE"]["value"]
        == "voiceplane-voiceplane-system-operator-tenant"
    )


# ---------------------------------------------------------------- quotas


def test_tenant_quota_and_limit_range_match_gateway_env() -> None:
    docs = render()
    quota = find(docs, "ResourceQuota", "voiceplane-tenant-quota")
    limits = find(docs, "LimitRange", "voiceplane-tenant-limits")
    assert quota["metadata"]["namespace"] == "voiceplane-agents"
    env = env_of(container(docs, "voiceplane-gateway"))
    quota_json = env["VOICEPLANE_TENANT_RESOURCE_QUOTA_JSON"]["value"]
    limits_json = env["VOICEPLANE_TENANT_LIMIT_RANGE_JSON"]["value"]
    assert json.loads(quota_json) == quota["spec"]["hard"]
    assert json.loads(limits_json) == limits["spec"]["limits"]
    hard = quota["spec"]["hard"]
    assert "requests.cpu" in hard
    # Disk, GPUs and VoiceAgent objects are bounded per tenant namespace.
    assert hard["requests.ephemeral-storage"] and hard["limits.ephemeral-storage"]
    assert hard["requests.nvidia.com/gpu"] == "0"
    assert hard["count/voiceagents.voiceplane.io"]
    container_limit = next(i for i in limits["spec"]["limits"] if i["type"] == "Container")
    assert container_limit["default"] and container_limit["defaultRequest"]
    for section in ("default", "defaultRequest", "max"):
        assert container_limit[section]["ephemeral-storage"], section
    for name in (
        "voiceplane-livekit-server",
        "voiceplane-gateway",
        "voiceplane-operator",
        "voiceplane-valkey",
    ):
        assert container(docs, name)["resources"]["limits"], name


# ---------------------------------------------------------------- NetworkPolicy


def test_agent_network_policy_is_single_source_of_truth() -> None:
    docs = render(*COTURN, *_media_literals(strong_secret(), strong_secret()))
    np = find(docs, "NetworkPolicy", "voiceplane-agents-isolation")
    env = env_of(container(docs, "voiceplane-gateway"))
    assert json.loads(env["VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON"]["value"]) == np["spec"]
    op_env = env_of(container(docs, "voiceplane-operator"))
    assert op_env["VOICEPLANE_REQUIRE_NETWORK_POLICY"]["value"] == "true"


def test_agent_network_policy_contents() -> None:
    docs = render(
        *COTURN, "networkPolicy.extraDeniedCidrs[0]=203.0.113.7/32",
    )  # fmt: skip
    spec = find(docs, "NetworkPolicy", "voiceplane-agents-isolation")["spec"]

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

    # Chart components are selected by component label, subchart pods by their chart name.
    by_component = {
        (labels.get("app.kubernetes.io/component") or labels.get("app.kubernetes.io/name")): r
        for r in egress
        if "podSelector" in r["to"][0]
        for labels in [r["to"][0]["podSelector"]["matchLabels"]]
    }
    assert by_component["gateway"]["ports"] == [{"protocol": "TCP", "port": 8000}]
    assert by_component["livekit-server"]["to"][0]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "livekit-server",
        "app.kubernetes.io/instance": "voiceplane",
    }
    lk_ports = by_component["livekit-server"]["ports"]
    assert {"protocol": "UDP", "port": 7882} in lk_ports
    assert {"protocol": "UDP", "port": 50000, "endPort": 50100} in lk_ports
    turn_ports = by_component["coturn"]["ports"]
    assert {"protocol": "UDP", "port": 49152, "endPort": 65535} in turn_ports

    internet = next(r for r in egress if r["to"][0].get("ipBlock", {}).get("cidr") == "0.0.0.0/0")
    excepts = set(internet["to"][0]["ipBlock"]["except"])
    assert PRIVATE_EXCEPTS | {"203.0.113.7/32"} <= excepts


def test_gateway_and_operator_default_deny_egress() -> None:
    docs = render()  # the baseline sets networkPolicy.apiServerCidrs[0]=172.18.0.2/32
    gw = find(docs, "NetworkPolicy", "voiceplane-gateway-egress")["spec"]
    op = find(docs, "NetworkPolicy", "voiceplane-operator-egress")["spec"]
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
        and r["to"][0]["namespaceSelector"]["matchLabels"].get("voiceplane.io/tenant") == "true"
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


# ---------------------------------------------------------------- persistence


def test_gateway_sqlite_on_pvc_with_recreate_and_read_only_root() -> None:
    docs = render()
    pvc = find(docs, "PersistentVolumeClaim", "voiceplane-gateway-data")
    assert pvc["spec"]["resources"]["requests"]["storage"] == "1Gi"
    dep = find(docs, "Deployment", "voiceplane-gateway")
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
    gw_c = container(docs, "voiceplane-gateway")
    env = env_of(gw_c)
    assert env["VOICEPLANE_DATABASE_URL"]["value"] == "sqlite+aiosqlite:////data/voiceplane.db"
    mounts = {m["mountPath"] for m in gw_c["volumeMounts"]}
    assert {"/data", "/tmp"} <= mounts
    for name in ("voiceplane-gateway", "voiceplane-operator", "voiceplane-valkey",
                 "voiceplane-livekit-server"):  # fmt: skip
        assert container(docs, name)["securityContext"]["readOnlyRootFilesystem"] is True, name


# Several replicas on an external database need a shared recording store (productionGuard).
S3_RECORDINGS = ("gateway.recordingStorage.backend=s3", "gateway.recordingStorage.s3.bucket=rec")


def test_sqlite_with_multiple_replicas_fails_and_external_db_uses_secret() -> None:
    render_error("gateway.replicas=2", message="SQLite")
    docs = render(
        "gateway.replicas=2",
        "gateway.databaseUrl=postgresql+asyncpg://u:p@db:5432/voiceplane",
        *S3_RECORDINGS,
    )  # fmt: skip
    dep = find(docs, "Deployment", "voiceplane-gateway")
    assert dep["spec"]["replicas"] == 2
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["key"] == "databaseUrl"
    pvcs = [d["metadata"]["name"] for d in docs if d["kind"] == "PersistentVolumeClaim"]
    assert pvcs == ["voiceplane-valkey"]  # no gateway-data PVC without SQLite


# ---------------------------------------------------------------- OAuth


def test_oauth_requires_domain_or_group_map_unless_open_registration() -> None:
    render_error("gateway.auth.oauth2.enabled=true", message="allowOpenRegistration")
    helm_template(
        "gateway.auth.oauth2.enabled=true",
        "gateway.auth.oauth2.allowedDomains=example.com",
    )  # fmt: skip
    docs = render(
        "gateway.auth.oauth2.enabled=true",
        "gateway.auth.oauth2.allowOpenRegistration=true",
        "gateway.auth.oauth2.adminEmails=root@example.com",
    )  # fmt: skip
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_OAUTH2_DEFAULT_ROLE"]["value"] == "viewer"
    assert env["VOICEPLANE_OAUTH2_ALLOW_OPEN_REGISTRATION"]["value"] == "true"
    assert env["VOICEPLANE_OAUTH2_ADMIN_EMAILS"]["value"] == "root@example.com"


# ---------------------------------------------------------------- operator env


def test_operator_internal_secret_required_and_allowlists() -> None:
    docs = render(
        "agents.allowedServiceAccounts={bot-a,bot-b}",
        "agents.allowedTolerationKeys={gpu}",
    )  # fmt: skip
    env = env_of(container(docs, "voiceplane-operator"))
    ref = env["VOICEPLANE_INTERNAL_AUTH_SECRET"]["valueFrom"]["secretKeyRef"]
    assert "optional" not in ref
    assert env["VOICEPLANE_ALLOWED_AGENT_SERVICE_ACCOUNTS"]["value"] == "bot-a,bot-b"
    assert env["VOICEPLANE_ALLOWED_TOLERATION_KEYS"]["value"] == "gpu"
    assert env["VOICEPLANE_ALLOWED_NODE_SELECTOR_KEYS"]["value"] == ""
    assert env["VOICEPLANE_FORCE_IMAGE_PULL_ALWAYS"]["value"] == "true"
    assert "VOICEPLANE_ALLOW_CUSTOM_SERVICE_ACCOUNTS" not in env


# ---------------------------------------------------------------- coturn


def test_coturn_uses_rest_auth_secret_and_denies_internal_ranges() -> None:
    docs = render(
        *COTURN, "coturn.allowClusterPeers=true",
        "coturn.allowedPeerCidrs={10.244.0.0/16}",
    )  # fmt: skip
    conf = find(docs, "ConfigMap", "voiceplane-coturn-config")["data"]["turnserver.conf"]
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
    coturn = container(docs, "voiceplane-coturn")
    script = coturn["args"][0]
    assert coturn["command"] == ["/bin/sh", "-c"]  # bypasses the image entrypoint's eval
    assert " -n" not in script  # -n would make turnserver ignore the config file
    assert "--static-auth-secret" not in script
    # The secret is appended at start-up into an in-memory file, never into the ConfigMap.
    assert "static-auth-secret=" not in conf
    assert "printf 'static-auth-secret=%s\\n' \"$TURN_SHARED_SECRET\"" in script
    assert "exec turnserver -c /run/coturn/turnserver.conf --db=/var/lib/coturn/turndb" in script
    assert env_of(coturn)["TURN_SHARED_SECRET"]["valueFrom"]["secretKeyRef"]["key"] == (
        "turnSharedSecret"
    )
    spec = find(docs, "Deployment", "voiceplane-coturn")["spec"]["template"]["spec"]
    run = next(v for v in spec["volumes"] if v["name"] == "run")
    assert run["emptyDir"]["medium"] == "Memory"
    mounts = {m["name"]: m["mountPath"] for m in coturn["volumeMounts"]}
    assert mounts["run"] == "/run/coturn"
    env = env_of(container(docs, "voiceplane-gateway"))
    assert env["VOICEPLANE_TURN_SHARED_SECRET"]["valueFrom"]["secretKeyRef"]["key"] == (
        "turnSharedSecret"
    )
    assert env["VOICEPLANE_INTERNAL_TURN_URLS"]["value"].startswith("turn:voiceplane-coturn.")
    assert env["VOICEPLANE_TURN_CREDENTIAL_TTL_SECONDS"]["value"] == "3600"
    assert "turn:" not in env["VOICEPLANE_ICE_SERVERS_JSON"]["value"]


# ---------------------------------------------------------------- metrics


def test_gateway_metrics_on_separate_unrouted_port() -> None:
    docs = render("observability.serviceMonitor.enabled=true")
    gw_c = container(docs, "voiceplane-gateway")
    assert {"name": "metrics", "containerPort": 9090} in gw_c["ports"]
    assert env_of(gw_c)["VOICEPLANE_METRICS_PORT"]["value"] == "9090"
    metrics_svc = find(docs, "Service", "voiceplane-gateway-metrics")
    assert metrics_svc["spec"]["type"] == "ClusterIP"
    assert metrics_svc["spec"]["ports"][0]["name"] == "metrics"
    public_ports = find(docs, "Service", "voiceplane-gateway")["spec"]["ports"]
    assert [p["name"] for p in public_ports] == ["http"]
    sm = find(docs, "ServiceMonitor", "voiceplane-metrics")
    assert [e["port"] for e in sm["spec"]["endpoints"]] == ["metrics"]


# ---------------------------------------------------------------- proxy secret


def test_dashboard_and_gateway_share_proxy_secret() -> None:
    for sets, name in (((), "voiceplane-app"), (GUARD_OFF, "voiceplane-secrets")):
        docs = render(base=sets) if sets else render()  # gateway.existingSecret, or chart-made
        dash = env_of(container(docs, "voiceplane-dashboard"))
        gw = env_of(container(docs, "voiceplane-gateway"))
        for env in (dash, gw):
            assert env["VOICEPLANE_PROXY_SHARED_SECRET"]["valueFrom"]["secretKeyRef"] == {
                "name": name,
                "key": "proxySharedSecret",
            }
    assert dash["VOICEPLANE_CSP_CONNECT_SRC"]["value"] == (
        "ws://localhost:7880 http://localhost:7880"
    )


# ---------------------------------------------------------------- images / kind


def test_image_digest_pinning() -> None:
    digest = "sha256:" + "a" * 64
    docs = render(f"gateway.image.digest={digest}", f"livekit-server.image.tag=v1.13.11@{digest}")
    assert container(docs, "voiceplane-gateway")["image"] == (
        f"ghcr.io/d-nyamkhuu/voiceplane/gateway@{digest}"
    )
    assert container(docs, "voiceplane-livekit-server")["image"] == (
        f"livekit/livekit-server:v1.13.11@{digest}"
    )
    render_error(f"livekit.imageDigest={digest}", message="moved to livekit-server.image.tag")
    assert container(docs, "voiceplane-operator")["image"] == (
        f"ghcr.io/d-nyamkhuu/voiceplane/operator:{APP_VERSION}"
    )


def test_kind_values_render_with_node_ports_and_no_bridge_exception() -> None:
    docs = render(values_files=[KIND_VALUES])
    dash = find(docs, "Service", "voiceplane-dashboard")["spec"]
    assert dash["type"] == "NodePort" and dash["ports"][0]["nodePort"] == 30080
    lk = find(docs, "Service", "voiceplane-livekit")["spec"]
    assert lk["type"] == "NodePort"
    np = find(docs, "NetworkPolicy", "voiceplane-agents-isolation")["spec"]
    cidrs = [r["to"][0]["ipBlock"]["cidr"] for r in np["egress"] if "ipBlock" in r["to"][0]]
    assert cidrs == ["0.0.0.0/0"]
    op_env = env_of(container(docs, "voiceplane-operator"))
    assert op_env["VOICEPLANE_FORCE_IMAGE_PULL_ALWAYS"]["value"] == "false"


def test_kind_port_mappings_bind_loopback_only() -> None:
    cfg = yaml.safe_load((ROOT / "deploy" / "kind" / "kind-config.yaml").read_text())
    mappings = [m for n in cfg["nodes"] for m in n.get("extraPortMappings", [])]
    assert mappings and all(m["listenAddress"] == "127.0.0.1" for m in mappings)
    kind_up = (ROOT / "deploy" / "kind" / "scripts" / "kind-up.sh").read_text()
    assert "values-kind.yaml" in kind_up and "adminPassword" in kind_up


def test_operator_never_overlaps_without_leader_election() -> None:
    # Two operators reconciling at once (old and new pod during a rolling upgrade) churn warm pods.
    dep = find(render(), "Deployment", "voiceplane-operator")
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
    ha = find(
        render("operator.leaderElection=true", "operator.replicas=2"),
        "Deployment",
        "voiceplane-operator",
    )
    assert "strategy" not in ha["spec"]


def test_python_images_run_under_tini() -> None:
    # The app must not be PID 1: the kernel drops a SIGTERM sent to PID 1 before the app installs
    # its handler, so a pod deleted during startup would linger for its whole grace period.
    text = (ROOT / "deploy" / "docker" / "python.Dockerfile").read_text(encoding="utf-8")
    stages = dict(re.findall(r"^FROM \S+ AS (\S+)\n(.*?)(?=^FROM |\Z)", text, re.M | re.S))
    assert "install -y --no-install-recommends tini" in stages["runtime"]
    for target in ("gateway", "operator", "runner-base"):
        assert re.search(r'^ENTRYPOINT \["tini", "--"', stages[target], re.M), target


def test_python_images_runtime_user_cannot_write_code() -> None:
    # Code and virtualenvs are copied root-owned, made read-only (go-w) and only then is the
    # runtime user (UID 10001) set, in every image target.
    text = (ROOT / "deploy" / "docker" / "python.Dockerfile").read_text(encoding="utf-8")
    assert "--chown" not in text
    stages = dict(re.findall(r"^FROM \S+ AS (\S+)\n(.*?)(?=^FROM |\Z)", text, re.M | re.S))
    for target in ("gateway", "operator", "runner-base"):
        body = stages[target]
        assert "COPY --from=" in body and "RUN chmod -R a+rX,go-w /app" in body, target
        user = body.index("USER 10001:10001")
        assert user > body.rindex("COPY ") and user > body.rindex("chmod"), target
    # Bot images add their module on top of runner-base, root-owned and read-only.
    example = (ROOT / "examples" / "livekit-agent" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM ${RUNNER_BASE}" in example and "--chown" not in example
    assert "COPY --chmod=0644 examples/livekit-agent/bot.py /app/bot.py" in example
    assert example.index("USER 10001:10001") > example.index("COPY ")
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for entry in ("**/.venv", "**/node_modules", ".git", "**/*.db", "**/.env", "**/__pycache__"):
        assert entry in ignore, entry


def test_helm_restricted_pod_security_pdb_and_egress_shm() -> None:
    redis_pw, lk_secret = strong_secret(), strong_secret()
    docs = render(
        *COTURN,
        *(
            v.replace("voiceplane-valkey", "sec-valkey")
            for v in _media_literals(redis_pw, lk_secret)
        ),
        "postgresql.enabled=true",
        f"postgresql.auth.password={strong_secret()}",
        f"postgresql.auth.postgresPassword={strong_secret()}",
        "livekit-server.livekit.webhook.urls[0]=http://sec-gateway:8000/internal/livekit/webhook",
        "egress.egress.ws_url=ws://sec-livekit-server:80",
        "gateway.recordingStorage.allowEphemeral=true",
        release="sec",
    )

    workloads = [d for d in docs if d.get("kind") in ("Deployment", "StatefulSet")]
    names = {d["metadata"]["name"] for d in workloads}
    assert {
        "sec-gateway", "sec-operator", "sec-dashboard", "sec-coturn", "sec-livekit-sip",
        "sec-livekit-server", "sec-egress", "sec-valkey", "sec-postgresql",
    } <= names  # fmt: skip
    for dep in workloads:
        name = dep["metadata"]["name"]
        pod_spec = dep["spec"]["template"]["spec"]
        pod_sc = pod_spec.get("securityContext", {})
        assert pod_sc.get("runAsNonRoot") is True, f"{name} missing pod runAsNonRoot"
        assert pod_sc.get("seccompProfile", {}).get("type") == "RuntimeDefault", (
            f"{name} missing seccompProfile"
        )
        for c in pod_spec["containers"] + pod_spec.get("initContainers", []):
            c_sc = c.get("securityContext", {})
            assert c_sc.get("allowPrivilegeEscalation") is False, (
                f"{name}/{c['name']} allowPrivilegeEscalation"
            )
            assert c_sc.get("capabilities", {}).get("drop") == ["ALL"], (
                f"{name}/{c['name']} drop ALL"
            )
        # No subchart pod gets an API token: their ServiceAccounts are rendered by this chart.
        sa = pod_spec.get("serviceAccountName")
        if sa and dep["metadata"]["name"] in ("sec-livekit-server", "sec-egress"):
            assert find(docs, "ServiceAccount", sa)["automountServiceAccountToken"] is False

    # Gateway readiness probe hits /readyz and dashboard disables automountServiceAccountToken
    gw = next(d for d in workloads if d["metadata"]["name"] == "sec-gateway")
    assert (
        gw["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]["path"]
        == "/readyz"
    )
    dash = next(d for d in workloads if d["metadata"]["name"] == "sec-dashboard")
    assert dash["spec"]["template"]["spec"]["automountServiceAccountToken"] is False

    # PDB: default gateway.replicas=1 omits gateway PDB; replicas=2 renders it
    pdbs_single = [d for d in docs if d.get("kind") == "PodDisruptionBudget"]
    assert [p["metadata"]["name"] for p in pdbs_single] == ["voiceplane-active-calls-pdb"]
    assert pdbs_single[0]["spec"]["unhealthyPodEvictionPolicy"] == "AlwaysAllow"

    pdbs_ha = render(
        "gateway.replicas=2",
        # SQLite on a RWO volume forces one replica; HA needs an external DB
        "gateway.databaseUrl=postgresql+asyncpg://voiceplane:pw@db:5432/voiceplane",
        *S3_RECORDINGS,
        show_only=["templates/pdb.yaml"],
    )
    assert {p["metadata"]["name"] for p in pdbs_ha} == {
        "voiceplane-gateway",
        "voiceplane-active-calls-pdb",
    }


def test_helm_redis_isolation_coturn_peer_denials_and_secret_configs() -> None:
    # Published defaults failing productionGuard (livekit.apiSecret included) are covered by
    # test_production_guard_rejects_explicit_dev_defaults above.
    # Verify split RBAC, Redis NetPol, Coturn deny rules and that configs are not ConfigMaps.
    docs = render(*COTURN, *_media_literals(strong_secret(), strong_secret()))
    rendered = yaml.safe_dump_all(docs)
    assert "denied-peer-ip=169.254.0.0-169.254.255.255" in rendered
    assert "no-loopback-peers" in rendered
    # Valkey (and its Sentinel / HAProxy pods) accept only the release's Redis clients.
    spec = find(docs, "NetworkPolicy", "voiceplane-valkey")["spec"]
    assert spec["podSelector"]["matchExpressions"] == [{
        "key": "app.kubernetes.io/name", "operator": "In",
        "values": ["valkey", "valkey-sentinel", "valkey-haproxy"],
    }]  # fmt: skip
    peers = [p["podSelector"] for r in spec["ingress"] for p in r["from"]]
    assert {
        "matchLabels": {"app.kubernetes.io/instance": "voiceplane"},
        "matchExpressions": [{"key": "app.kubernetes.io/component", "operator": "In",
                              "values": ["gateway", "livekit-sip"]}],
    } in peers  # fmt: skip
    peers = [p.get("matchLabels") for p in peers]
    assert {
        "app.kubernetes.io/instance": "voiceplane",
        "app.kubernetes.io/name": "livekit-server",
    } in peers


# ---------------------------------------------------------------- release-namespace policies

_ALL_MEDIA = (
    *_media_literals(strong_secret(), strong_secret()),
    "coturn.enabled=true",
    "coturn.sharedSecret=coturn-shared-secret-0123456789abcdef",
)


def _internet_rule(rules: list[dict]) -> dict:
    return next(
        r for r in rules
        if r.get("to") and r["to"][0].get("ipBlock", {}).get("cidr") == "0.0.0.0/0"
    )  # fmt: skip


def test_release_namespace_is_default_deny_and_every_component_has_a_policy() -> None:
    docs = render(*_ALL_MEDIA)
    nps = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    deny = nps["voiceplane-default-deny"]
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}

    # Every workload's pod labels are matched by some allow policy other than default-deny.
    def selects(spec: dict, labels: dict) -> bool:
        sel = spec["podSelector"]
        if not sel:
            return False
        if any(labels.get(k) != v for k, v in sel.get("matchLabels", {}).items()):
            return False
        return all(labels.get(e["key"]) in e["values"] for e in sel.get("matchExpressions", []))

    for d in docs:
        if d["kind"] not in ("Deployment", "StatefulSet", "DaemonSet"):
            continue
        labels = d["spec"]["template"]["metadata"]["labels"]
        assert any(selects(spec, labels) for name, spec in nps.items()
                   if name != "voiceplane-agents-isolation"), d["metadata"]["name"]  # fmt: skip

    assert "voiceplane-default-deny" not in {
        d["metadata"]["name"] for d in render(*_ALL_MEDIA, "networkPolicy.defaultDeny=false")
    }


def test_livekit_egress_is_locked_to_livekit_redis_and_public_https() -> None:
    spec = find(render(*_ALL_MEDIA), "NetworkPolicy", "voiceplane-livekit-egress")["spec"]
    assert spec["policyTypes"] == ["Ingress", "Egress"] and "ingress" not in spec
    internet = _internet_rule(spec["egress"])
    assert internet["ports"] == [{"protocol": "TCP", "port": 443}]
    assert set(internet["to"][0]["ipBlock"]["except"]) >= PRIVATE_EXCEPTS  # 169.254/16 metadata
    # No API-server rule and nothing else on private ranges unless explicitly listed.
    assert not any(any(p.get("port") == 6443 for p in r.get("ports", [])) for r in spec["egress"])
    extra = find(
        render(*_ALL_MEDIA, "networkPolicy.livekitEgressAllowedEgressCidrs[0]=10.96.0.0/12"),
        "NetworkPolicy",
        "voiceplane-livekit-egress",
    )["spec"]["egress"]
    assert {"to": [{"ipBlock": {"cidr": "10.96.0.0/12"}}]} in extra


def test_media_components_never_reach_private_ranges_by_default() -> None:
    docs = render(*_ALL_MEDIA)
    for name in ("voiceplane-livekit", "voiceplane-livekit-sip", "voiceplane-coturn"):  # policies
        spec = find(docs, "NetworkPolicy", name)["spec"]
        internet = _internet_rule(spec["egress"])
        assert set(internet["to"][0]["ipBlock"]["except"]) >= PRIVATE_EXCEPTS, name
        private = [
            r for r in spec["egress"]
            if r.get("to") and "ipBlock" in r["to"][0] and r is not internet
        ]  # fmt: skip
        assert private == [], (name, private)
    dash = find(docs, "NetworkPolicy", "voiceplane-dashboard")["spec"]
    assert dash["ingress"] == [{"ports": [{"protocol": "TCP", "port": 8080}]}]
    assert not any("ipBlock" in str(r) for r in dash["egress"])


def test_coturn_cluster_peers_become_ipblocks() -> None:
    spec = find(
        render(
            *_ALL_MEDIA,
            "coturn.allowClusterPeers=true",
            "coturn.allowedPeerCidrs={10.244.0.0/16,10.0.0.5,10.1.0.1-10.1.0.9}",
        ),
        "NetworkPolicy",
        "voiceplane-coturn",
    )["spec"]
    cidrs = [r["to"][0]["ipBlock"]["cidr"] for r in spec["egress"] if "ipBlock" in str(r)]
    assert "10.244.0.0/16" in cidrs and "10.0.0.5/32" in cidrs
    assert not any("-" in c for c in cidrs)


def test_egress_subchart_runs_non_root_with_a_writable_rootfs() -> None:
    """The official egress chart mounts no volumes, and its entrypoint writes pulseaudio state and
    staged recordings under /home/egress: the root filesystem stays writable for egress only."""
    docs = render(*_media_literals(strong_secret(), strong_secret()))
    egress = container(docs, "voiceplane-egress")
    assert "readOnlyRootFilesystem" not in egress["securityContext"]
    assert egress["securityContext"]["allowPrivilegeEscalation"] is False
    pod = find(docs, "Deployment", "voiceplane-egress")["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsUser"] == 1001
    render_error("livekitEgress.enabled=true", message="livekitEgress was replaced")
