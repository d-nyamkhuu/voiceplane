"""External Redis / PostgreSQL / S3 / LiveKit and pre-created infrastructure credentials.

Most renders start from helm_render.CLIENT_SIDE (or the same baseline with every credential in a
component's existingSecret instead of explicit values), so the productionGuard paths a GitOps
install takes are the ones exercised.
"""

from __future__ import annotations

from typing import Any

import yaml
from helm_render import (
    API_CIDR,
    GUARD_OFF,
    INFRA_SECRETS,
    container,
    env,
    find,
    render,
    render_error,
    requires_helm,
    secret_data,
    strong_secret,
)

pytestmark = requires_helm

EXTERNAL = ("valkey.enabled=false", "redis.externalUrl=rediss://valkey.example.internal:6380/2")
# CLIENT_SIDE without explicit infrastructure values: every credential comes from a Secret. The
# bundled Valkey reads the same pre-created Secret and key as the other components.
COMPONENT_SECRETS: tuple[str, ...] = (
    "redis.existingSecret=vp-redis",
    "redis.existingSecretPasswordKey=auth-token",
    "valkey.auth.usersExistingSecret=vp-redis",
    "valkey.auth.aclUsers.default.passwordKey=auth-token",
    "livekit.existingSecret=vp-livekit",
    "livekit.existingSecretApiKeyKey=key",
    "livekit.existingSecretApiSecretKey=secret",
    # livekit.existingSecret cannot be read without cluster access: bring the key file too.
    "livekit-server.storeKeysInSecret.existingSecret=vp-livekit-keyfile",
)
SECRETS_BASE: tuple[str, ...] = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    *COMPONENT_SECRETS,
)
COTURN_ON = "coturn.enabled=true"
REDIS_PW = strong_secret()
LK_SECRET = strong_secret()


def media(address: str = "voiceplane-valkey:6379", password: str = REDIS_PW) -> tuple[str, ...]:
    """SIP + Egress on: livekit-server and egress then need their literal Redis block."""
    return (
        "sip.enabled=true",
        "egress.enabled=true",
        f"egress.egress.api_secret={LK_SECRET}",
        f"egress.egress.redis.address={address}",
        f"egress.egress.redis.password={password}",
        f"livekit-server.livekit.redis.address={address}",
        f"livekit-server.livekit.redis.password={password}",
    )


def _names(docs: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(d["kind"], d["metadata"]["name"]) for d in docs}


def _secret_refs(docs: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, str]]:
    """(deployment, env var) -> (secret name, key) for every secretKeyRef env var."""
    out: dict[tuple[str, str], tuple[str, str]] = {}
    for d in docs:
        if d["kind"] != "Deployment":
            continue
        for c in d["spec"]["template"]["spec"]["containers"]:
            for e in c.get("env", []):
                ref = e.get("valueFrom", {}).get("secretKeyRef")
                if ref:
                    out[(d["metadata"]["name"], e["name"])] = (ref["name"], ref["key"])
    return out


def _body(docs: list[dict[str, Any]], deployment: str, var: str) -> dict[str, Any]:
    return yaml.safe_load(env(container(docs, deployment))[var]["value"])


def _configmap(docs: list[dict[str, Any]], name: str) -> dict[str, Any]:
    return yaml.safe_load(find(docs, "ConfigMap", name)["data"]["config.yaml"])


# ---------------------------------------------------------------- external Redis


def test_external_redis_deploys_no_bundled_valkey() -> None:
    docs = render(*EXTERNAL)
    assert not [n for n in _names(docs) if "valkey" in n[1] or "redis" in n[1]]
    # No control-plane egress rule still points at the (absent) bundled Valkey pods.
    for policy in ("voiceplane-gateway-egress", "voiceplane-operator-egress"):
        rendered = yaml.safe_dump(find(docs, "NetworkPolicy", policy))
        assert "valkey" not in rendered, policy


def test_external_redis_url_stays_credential_free_and_the_password_is_a_secret_ref() -> None:
    docs = render(*EXTERNAL, "redis.username=voiceplane")
    # The operator keeps no state in Redis and gets no Redis settings at all.
    assert not [k for k in env(container(docs, "voiceplane-operator")) if "REDIS" in k]
    for dep, prefix in (("voiceplane-gateway", "VOICEPLANE_"),):
        e = env(container(docs, dep))
        assert e[f"{prefix}REDIS_URL"]["value"] == "rediss://valkey.example.internal:6380/2"
        assert e[f"{prefix}REDIS_USERNAME"]["value"] == "voiceplane"
        assert e[f"{prefix}REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
            "name": "voiceplane-secrets",
            "key": "redisPassword",
        }
    # The bundled URL (the valkey subchart's Service) never interpolates the password either.
    bundled = env(container(render(), "voiceplane-gateway"))["VOICEPLANE_REDIS_URL"]["value"]
    assert bundled == "redis://voiceplane-valkey.voiceplane-system.svc.cluster.local:6379/0"


def test_external_redis_without_a_password_sends_none() -> None:
    sets = [s for s in INFRA_SECRETS if not s.startswith("redis.password=")]
    docs = render(*EXTERNAL, base=("platform.clientSideRender=true", *API_CIDR,
                                   "gateway.existingSecret=voiceplane-app", *sets))  # fmt: skip
    assert "VOICEPLANE_REDIS_PASSWORD" not in env(container(docs, "voiceplane-gateway"))
    assert "redisPassword" not in secret_data(docs, "voiceplane-secrets")


def test_livekit_sip_and_egress_follow_the_external_redis_tls_user_and_port() -> None:
    sets = (*media(address="valkey.example.internal:6380"),
            "livekit-server.livekit.redis.username=voiceplane",
            "livekit-server.livekit.redis.use_tls=true",
            "egress.egress.redis.username=voiceplane",
            "egress.egress.redis.use_tls=true")  # fmt: skip
    # The egress literals supply the Redis password and the LiveKit API secret.
    base = tuple(s for s in INFRA_SECRETS
                 if not s.startswith(("redis.password=", "livekit.apiSecret=")))  # fmt: skip
    docs = render(*EXTERNAL, "redis.username=voiceplane", *sets,
                  base=("platform.clientSideRender=true", *API_CIDR,
                        "gateway.existingSecret=voiceplane-app", *base))  # fmt: skip
    # The bundled SIP bridge gets it from the chart (password from the Secret via env).
    assert _body(docs, "voiceplane-livekit-sip", "SIP_CONFIG_BODY")["redis"] == {
        "address": "valkey.example.internal:6380",
        "username": "voiceplane",
        "password": "$(REDIS_PASSWORD)",
        "tls": {"enabled": True, "insecure": False},
    }
    # livekit-server and egress carry the literal values (validated to match).
    for cm in ("voiceplane-livekit-server", "voiceplane-egress"):
        redis = _configmap(docs, cm)["redis"]
        assert redis["address"] == "valkey.example.internal:6380", cm
        assert redis["use_tls"] is True and redis["username"] == "voiceplane", cm
    # The literals are the release's Redis password and API secret (stored for the others).
    chart = secret_data(docs, "voiceplane-secrets")
    assert chart["redisPassword"] == REDIS_PW and chart["livekitApiSecret"] == LK_SECRET
    # Mismatched literals are refused with the value to set.
    render_error(*EXTERNAL, *media(address="valkey.example.internal:6379"),
                 message='set it to "valkey.example.internal:6380"', base=GUARD_OFF)  # fmt: skip
    render_error(
        *EXTERNAL,
        *media(address="valkey.example.internal:6380"),
        message="set livekit-server.livekit.redis.use_tls=true",
        base=GUARD_OFF,
    )


def test_redis_configuration_errors() -> None:
    render_error("valkey.enabled=false", message="valkey.enabled=false requires redis.externalUrl")
    for url in ("rediss://:pw@valkey.example:6380/0", "redis://user:pw@valkey.example/0"):
        render_error("valkey.enabled=false", f"redis.externalUrl={url}",
                     message="must not contain credentials")  # fmt: skip
    render_error("valkey.enabled=false", "redis.externalUrl=valkey.example:6379",
                 message="must start with redis://")  # fmt: skip
    render_error("redis.externalUrl=redis://valkey.example:6379/0",
                 message="set valkey.enabled=false to use the external Redis")  # fmt: skip
    render(*EXTERNAL)


def test_removed_redis_livekit_and_egress_keys_are_refused_with_their_new_home() -> None:
    for sets, message in (
        (("redis.enabled=false",), "redis.enabled moved to valkey.enabled"),
        (("redis.persistence.enabled=false",), "redis.persistence moved to valkey.persistence"),
        (("redis.image=valkey/valkey:9",), "redis.image moved to valkey.image"),
        (("livekit.enabled=false",), "livekit.enabled moved to livekit-server.enabled"),
        (("livekit.hostNetwork=true",), "livekit.hostNetwork moved to livekit-server.podHost"),
        (("livekit.service.wsPort=7880",), "wsPort moved to livekit-server.livekit.port"),
        (("livekitEgress.enabled=true",), "livekitEgress was replaced by the official egress"),
    ):  # fmt: skip
        render_error(*sets, message=message, base=GUARD_OFF)


# ---------------------------------------------------------------- component Secrets


def test_each_component_reads_its_credential_from_its_own_secret_and_key() -> None:
    docs = render(COTURN_ON, "coturn.existingSecret=vp-turn", *media(), base=SECRETS_BASE)
    refs = _secret_refs(docs)
    expected = {
        "VOICEPLANE_PROXY_SHARED_SECRET": ("voiceplane-app", "proxySharedSecret"),
        "VOICEPLANE_REDIS_PASSWORD": ("vp-redis", "auth-token"),
        "VOICEPLANE_LIVEKIT_API_KEY": ("vp-livekit", "key"),
        "VOICEPLANE_LIVEKIT_API_SECRET": ("vp-livekit", "secret"),
        "VOICEPLANE_TURN_SHARED_SECRET": ("vp-turn", "sharedSecret"),
    }
    for var, ref in expected.items():
        assert refs[("voiceplane-gateway", var)] == ref, var
    assert (
        refs[("voiceplane-dashboard", "VOICEPLANE_PROXY_SHARED_SECRET")]
        == expected["VOICEPLANE_PROXY_SHARED_SECRET"]
    )
    assert ("voiceplane-operator", "REDIS_PASSWORD") not in refs
    assert refs[("voiceplane-livekit-sip", "REDIS_PASSWORD")] == ("vp-redis", "auth-token")
    assert refs[("voiceplane-livekit-sip", "LIVEKIT_API_SECRET")] == ("vp-livekit", "secret")
    assert refs[("voiceplane-coturn", "TURN_SHARED_SECRET")] == ("vp-turn", "sharedSecret")
    # The Valkey subchart reads the same Secret and key; livekit-server mounts the given key file.
    valkey = yaml.safe_dump(
        [d for d in docs if d["metadata"]["name"].startswith("voiceplane-valkey")]
    )
    assert "vp-redis" in valkey and "auth-token" in valkey
    lk = find(docs, "Deployment", "voiceplane-livekit-server")["spec"]["template"]["spec"]
    assert {"name": "keys-volume", "secret": {"secretName": "vp-livekit-keyfile",
                                              "defaultMode": 0o600}} in lk["volumes"]  # fmt: skip
    assert ("Secret", "voiceplane-livekit-keys") not in _names(docs)
    # The chart Secret holds no copy of any of them.
    infra = {"proxySharedSecret", "redisPassword", "livekitApiKey", "livekitApiSecret",
             "turnSharedSecret"}  # fmt: skip
    assert not infra & set(secret_data(docs, "voiceplane-secrets"))


def test_components_without_their_own_secret_keep_the_chart_managed_credential() -> None:
    # Only Redis brings its own Secret; LiveKit's keys stay generated in the chart Secret.
    docs = render("redis.existingSecret=vp-redis", "valkey.auth.usersExistingSecret=vp-redis",
                  "valkey.auth.aclUsers.default.passwordKey=password", base=GUARD_OFF)  # fmt: skip
    refs = _secret_refs(docs)
    assert refs[("voiceplane-gateway", "VOICEPLANE_REDIS_PASSWORD")] == ("vp-redis", "password")
    assert refs[("voiceplane-gateway", "VOICEPLANE_LIVEKIT_API_SECRET")] == (
        "voiceplane-secrets", "livekitApiSecret")  # fmt: skip
    chart = secret_data(docs, "voiceplane-secrets")
    assert "redisPassword" not in chart and "livekitApiSecret" in chart
    # Valkey left on the chart Secret while the others use vp-redis: refused.
    render_error("redis.existingSecret=vp-redis", base=GUARD_OFF,
                 message='set valkey.auth.usersExistingSecret="vp-redis"')  # fmt: skip


def test_an_external_redis_secret_always_sends_a_password() -> None:
    docs = render(*EXTERNAL, "redis.existingSecret=vp-redis", base=GUARD_OFF)
    assert env(container(docs, "voiceplane-gateway"))["VOICEPLANE_REDIS_PASSWORD"]["valueFrom"][
        "secretKeyRef"
    ] == {"name": "vp-redis", "key": "password"}


def test_a_component_secret_refuses_the_matching_explicit_value() -> None:
    for extra, message in (
        (("redis.existingSecret=s", f"redis.password={strong_secret()}"),
         'redis.password cannot be combined with redis.existingSecret; put the value in that '
         'Secret (key "password")'),
        (("livekit.existingSecret=s", "livekit.apiKey=APIabcdef"),
         "livekit.apiKey cannot be combined with livekit.existingSecret"),
        (("livekit.existingSecret=s", f"livekit.apiSecret={strong_secret()}"),
         "livekit.apiSecret cannot be combined with livekit.existingSecret"),
        ((COTURN_ON, "coturn.existingSecret=s", f"coturn.sharedSecret={strong_secret()}"),
         "coturn.sharedSecret cannot be combined with coturn.existingSecret"),
        ((f"gateway.proxySharedSecret={strong_secret()}",),
         "gateway.proxySharedSecret cannot be combined with gateway.existingSecret"),
    ):  # fmt: skip
        render_error(*extra, message=message, base=GUARD_OFF + ("gateway.existingSecret=app",))


def test_proxy_shared_secret_must_be_safe_inside_an_nginx_quoted_header() -> None:
    render_error('gateway.proxySharedSecret=' + "a" * 32 + '"$host', base=GUARD_OFF,
                 message="gateway.proxySharedSecret may only contain")  # fmt: skip


def test_client_side_render_names_each_credential_and_its_secret_option() -> None:
    base = ("platform.clientSideRender=true", *API_CIDR, "gateway.existingSecret=voiceplane-app")
    stderr = render_error(message="cannot keep generated infrastructure secrets", base=base)
    assert "redis.password (or redis.existingSecret)" in stderr
    assert "livekit.apiSecret (or livekit.existingSecret)" in stderr
    assert "proxySharedSecret" not in stderr  # already from gateway.existingSecret
    assert "livekit.apiKey" not in stderr  # the livekit-server webhook literal supplies it
    render(base=SECRETS_BASE)  # nothing generated: renders
    # livekit.existingSecret cannot be read offline: the key file must be brought along.
    render_error(base=tuple(s for s in SECRETS_BASE if "storeKeysInSecret" not in s),
                 message="livekit.existingSecret without cluster access")  # fmt: skip


def test_external_livekit_keys_from_its_own_secret() -> None:
    docs = render(
        "livekit-server.enabled=false",
        "livekit.internalUrl=wss://livekit.example.com",
        "sip.enabled=true",
        base=SECRETS_BASE,
    )
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_LIVEKIT_ENABLED"]["value"] == "true"
    assert gw["VOICEPLANE_LIVEKIT_INTERNAL_URL"]["value"] == "wss://livekit.example.com"
    ref = gw["VOICEPLANE_LIVEKIT_API_SECRET"]["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "vp-livekit", "key": "secret"}  # required, not optional
    # SIP talks to the external LiveKit too, not to a bundled server that does not exist.
    assert _body(docs, "voiceplane-livekit-sip", "SIP_CONFIG_BODY")["ws_url"] == (
        "wss://livekit.example.com"
    )
    assert not [n for n in _names(docs) if "livekit-server" in n[1]]


# ---------------------------------------------------------------- gateway S3, CA bundles


def test_s3_recordings_can_use_workload_identity_or_static_keys() -> None:
    s3 = ("gateway.recordingStorage.backend=s3", "gateway.recordingStorage.s3.bucket=rec")
    arn = "arn:aws:iam::123456789012:role/voiceplane-recordings"
    docs = render(*s3, f"gateway.serviceAccount.annotations.eks\\.amazonaws\\.com/role-arn={arn}")
    gw = env(container(docs, "voiceplane-gateway"))
    assert "VOICEPLANE_RECORDING_S3_ACCESS_KEY" not in gw  # the AWS credential chain is used
    sa = find(docs, "ServiceAccount", "voiceplane-gateway")
    assert sa["metadata"]["annotations"] == {"eks.amazonaws.com/role-arn": arn}

    docs = render(*s3, "gateway.recordingStorage.s3.existingSecret=rec-keys")
    gw = env(container(docs, "voiceplane-gateway"))
    token = gw["VOICEPLANE_RECORDING_S3_SESSION_TOKEN"]["valueFrom"]["secretKeyRef"]
    assert token == {"name": "rec-keys", "key": "AWS_SESSION_TOKEN", "optional": True}


def _egress_metadata_rules(docs: list[dict[str, Any]], policy_name: str) -> list[dict[str, Any]]:
    egress = find(docs, "NetworkPolicy", policy_name)["spec"]["egress"]
    return [
        r for r in egress
        if any(t.get("ipBlock", {}).get("cidr", "").startswith("169.254.") for t in r["to"])
    ]  # fmt: skip


def _gateway_egress_metadata_rules(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return _egress_metadata_rules(docs, "voiceplane-gateway-egress")


_GKE_METADATA_RULES = [
    {"to": [{"ipBlock": {"cidr": "169.254.169.252/32"}}],
     "ports": [{"protocol": "TCP", "port": 987}, {"protocol": "TCP", "port": 988}]},
    {"to": [{"ipBlock": {"cidr": "169.254.169.254/32"}}],
     "ports": [{"protocol": "TCP", "port": 80}]},
]  # fmt: skip


def test_gcs_recordings_with_gke_workload_identity() -> None:
    gcs = ("gateway.recordingStorage.backend=gcs", "gateway.recordingStorage.gcs.bucket=rec")
    gsa = "rec@proj.iam.gserviceaccount.com"
    docs = render(
        *gcs, f"gateway.serviceAccount.annotations.iam\\.gke\\.io/gcp-service-account={gsa}"
    )
    gw = env(container(docs, "voiceplane-gateway"))
    assert gw["VOICEPLANE_RECORDING_STORAGE_BACKEND"]["value"] == "gcs"
    assert gw["VOICEPLANE_RECORDING_GCS_BUCKET"]["value"] == "rec"
    assert "VOICEPLANE_RECORDING_GCS_CREDENTIALS_FILE" not in gw
    sa = find(docs, "ServiceAccount", "voiceplane-gateway")
    assert sa["metadata"]["annotations"] == {"iam.gke.io/gcp-service-account": gsa}
    # Exactly the GKE metadata server ports, nothing else in link-local space.
    assert _gateway_egress_metadata_rules(docs) == _GKE_METADATA_RULES
    # Several replicas share the bucket: the per-pod filesystem guard does not apply.
    render(*gcs, "gateway.replicas=2",
           "gateway.databaseUrl=postgresql+asyncpg://vp:" + "x" * 32 + "@db:5432/vp")  # fmt: skip


def test_livekit_egress_gcs_workload_identity_opens_only_gke_metadata() -> None:
    lk_secret = "lk-egress-secret-0123456789abcdef"
    redis_pw = "redis-egress-pass-0123456789abcdef"
    base = (
        "egress.enabled=true",
        f"livekit.apiSecret={lk_secret}",
        f"egress.egress.api_secret={lk_secret}",
        f"redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
        "egress.egress.redis.address=voiceplane-valkey:6379",
        f"egress.egress.redis.password={redis_pw}",
    )
    # Default / S3 egress never opens the metadata server.
    assert _egress_metadata_rules(render(*base), "voiceplane-livekit-egress") == []
    assert (
        _egress_metadata_rules(
            render(*base, "egress.egress.storage.s3.bucket=rec"), "voiceplane-livekit-egress"
        )
        == []
    )
    # GCS storage without static credentials opens exactly the GKE metadata server ports.
    docs = render(*base, "egress.egress.storage.gcp.bucket=rec")
    assert _egress_metadata_rules(docs, "voiceplane-livekit-egress") == _GKE_METADATA_RULES
    # Legacy top-level gcp.bucket and Workload Identity SA annotation work the same way.
    docs_legacy = render(*base, "egress.egress.gcp.bucket=rec")
    assert _egress_metadata_rules(docs_legacy, "voiceplane-livekit-egress") == _GKE_METADATA_RULES
    gsa = "egress@proj.iam.gserviceaccount.com"
    docs_sa = render(
        *base, f"egress.serviceAccount.annotations.iam\\.gke\\.io/gcp-service-account={gsa}"
    )
    assert _egress_metadata_rules(docs_sa, "voiceplane-livekit-egress") == _GKE_METADATA_RULES
    # Static credentials_json / credentials keep the metadata server blocked.
    docs_key = render(
        *base,
        "egress.egress.storage.gcp.bucket=rec",
        "egress.egress.storage.gcp.credentials_json={}",
    )
    assert _egress_metadata_rules(docs_key, "voiceplane-livekit-egress") == []
    docs_key_alt = render(
        *base,
        "egress.egress.gcp.bucket=rec",
        "egress.egress.gcp.credentials={}",
    )
    assert _egress_metadata_rules(docs_key_alt, "voiceplane-livekit-egress") == []


def test_dns_policy_allows_gke_node_local_dns_pods_by_default() -> None:
    docs = render()
    egress = find(docs, "NetworkPolicy", "voiceplane-gateway-egress")["spec"]["egress"]
    dns = next(r for r in egress if any(p["port"] == 53 for p in r.get("ports", [])))
    selectors = [p["podSelector"]["matchLabels"] for p in dns["to"] if "podSelector" in p]
    assert selectors == [{"k8s-app": "kube-dns"}, {"k8s-app": "node-local-dns"}]


def test_split_protocols_renders_single_protocol_loadbalancers_for_gke() -> None:
    lk_secret = "lk-split-secret-0123456789abcdef"
    redis_pw = "redis-split-pass-0123456789abcdef"
    docs = render(
        "livekit.service.type=LoadBalancer",
        "livekit.service.splitProtocols=true",
        "livekit.service.annotations.shared=yes",
        "livekit.service.udpAnnotations.proto=udp",
        "sip.enabled=true",
        "sip.service.type=LoadBalancer",
        "sip.service.splitProtocols=true",
        "sip.service.annotations.shared=yes",
        "sip.service.tcpAnnotations.proto=tcp",
        "coturn.enabled=true",
        "coturn.sharedSecret=turn-split-secret-0123456789abcdef",
        "coturn.tls.enabled=true",
        "coturn.tls.secretName=coturn-tls",
        "coturn.service.type=LoadBalancer",
        "coturn.service.splitProtocols=true",
        "coturn.service.annotations.shared=yes",
        "coturn.service.tcpAnnotations.proto=tcp",
        f"livekit.apiSecret={lk_secret}",
        f"redis.password={redis_pw}",
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
    )

    lk_tcp = find(docs, "Service", "voiceplane-livekit")
    lk_udp = find(docs, "Service", "voiceplane-livekit-udp")
    assert {p["protocol"] for p in lk_tcp["spec"]["ports"]} == {"TCP"}
    assert {p["protocol"] for p in lk_udp["spec"]["ports"]} == {"UDP"}
    assert lk_udp["metadata"]["annotations"] == {"shared": "yes", "proto": "udp"}

    sip_udp = find(docs, "Service", "voiceplane-livekit-sip")
    sip_tcp = find(docs, "Service", "voiceplane-livekit-sip-tcp")
    assert {p["protocol"] for p in sip_udp["spec"]["ports"]} == {"UDP"}
    assert {p["protocol"] for p in sip_tcp["spec"]["ports"]} == {"TCP"}
    assert sip_tcp["metadata"]["annotations"] == {"shared": "yes", "proto": "tcp"}

    turn_udp = find(docs, "Service", "voiceplane-coturn")
    turn_tcp = find(docs, "Service", "voiceplane-coturn-tcp")
    assert {p["protocol"] for p in turn_udp["spec"]["ports"]} == {"UDP"}
    assert {p["protocol"] for p in turn_tcp["spec"]["ports"]} == {"TCP"}
    assert turn_tcp["metadata"]["annotations"] == {"shared": "yes", "proto": "tcp"}


def test_dashboard_and_gateway_services_render_annotations() -> None:
    docs = render(
        "dashboard.service.type=LoadBalancer",
        "dashboard.service.annotations.aws-lb=nlb",
        "gateway.service.type=LoadBalancer",
        "gateway.service.annotations.aws-lb=internal",
    )
    dash = find(docs, "Service", "voiceplane-dashboard")
    gw = find(docs, "Service", "voiceplane-gateway")
    assert dash["metadata"]["annotations"] == {"aws-lb": "nlb"}
    assert gw["metadata"]["annotations"] == {"aws-lb": "internal"}


def test_gcs_recordings_with_a_service_account_key_never_open_the_metadata_server() -> None:
    docs = render(
        "gateway.recordingStorage.backend=gcs",
        "gateway.recordingStorage.gcs.bucket=rec",
        "gateway.recordingStorage.gcs.existingSecret=gcs-key",
        "gateway.recordingStorage.gcs.endpoint=https://storage.example.internal",
    )
    gw = env(container(docs, "voiceplane-gateway"))
    path = gw["VOICEPLANE_RECORDING_GCS_CREDENTIALS_FILE"]["value"]
    assert path == "/var/run/secrets/voiceplane-gcs/credentials.json"
    assert gw["VOICEPLANE_RECORDING_GCS_ENDPOINT"]["value"] == "https://storage.example.internal"
    spec = find(docs, "Deployment", "voiceplane-gateway")["spec"]["template"]["spec"]
    vol = next(v for v in spec["volumes"] if v["name"] == "gcs-credentials")
    assert vol["secret"]["secretName"] == "gcs-key"
    mount = next(m for m in spec["containers"][0]["volumeMounts"] if m["name"] == "gcs-credentials")
    assert mount == {"name": "gcs-credentials", "mountPath": "/var/run/secrets/voiceplane-gcs",
                     "readOnly": True}  # fmt: skip
    assert _gateway_egress_metadata_rules(docs) == []
    assert _gateway_egress_metadata_rules(render()) == []  # never by default


def test_recording_storage_backend_and_bucket_are_validated() -> None:
    # values.schema.json rejects it first; templates/validate.yaml keeps the same check.
    render_error("gateway.recordingStorage.backend=azure",
                 message='must be one of the following: "filesystem", "s3", "gcs"')  # fmt: skip
    render_error(
        "gateway.recordingStorage.backend=gcs",
        message="requires gateway.recordingStorage.gcs.bucket",
    )
    render_error(
        "gateway.recordingStorage.backend=s3", message="requires gateway.recordingStorage.s3.bucket"
    )


def test_extra_env_volumes_and_mounts_for_a_postgres_ca_bundle() -> None:
    values = {
        "gateway": {
            "extraEnv": [{"name": "PGSSLROOTCERT", "value": "/etc/voiceplane/db-ca/ca.crt"}],
            "extraVolumes": [{"name": "db-ca", "secret": {"secretName": "voiceplane-db-ca"}}],
            "extraVolumeMounts": [
                {"name": "db-ca", "mountPath": "/etc/voiceplane/db-ca", "readOnly": True}
            ],
        },
        "operator": {
            "extraEnv": [{"name": "SSL_CERT_FILE", "value": "/etc/ca/bundle.pem"}],
            "extraVolumes": [{"name": "ca", "configMap": {"name": "corp-ca"}}],
            "extraVolumeMounts": [{"name": "ca", "mountPath": "/etc/ca", "readOnly": True}],
        },
    }
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values, f)
    docs = render(values_files=[f.name])
    for dep, comp in (("voiceplane-gateway", "gateway"), ("voiceplane-operator", "operator")):
        spec = find(docs, "Deployment", dep)["spec"]["template"]["spec"]
        c = spec["containers"][0]
        assert values[comp]["extraEnv"][0] in c["env"], dep
        assert values[comp]["extraVolumeMounts"][0] in c["volumeMounts"], dep
        assert values[comp]["extraVolumes"][0] in spec["volumes"], dep
        assert {"name": "tmp", "mountPath": "/tmp"} in c["volumeMounts"], dep  # chart's own kept
