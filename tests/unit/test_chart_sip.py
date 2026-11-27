"""Helm chart tests for the LiveKit SIP bridge (sip.*) and the image values layout.

LiveKit publishes no SIP chart, so this chart renders the bridge with the value layout of the
official livekit-server / egress charts: replicaCount, image.repository/tag/pullPolicy,
podHostNetwork and a sip.sip block passed through as livekit/sip's config.yaml.
"""

from __future__ import annotations

import yaml
from helm_render import (
    API_CIDR,
    GUARD_OFF,
    container,
    env,
    find,
    render,
    render_error,
    requires_helm,
    strong_secret,
)

pytestmark = requires_helm

REDIS_PW = strong_secret()
LK_SECRET = strong_secret()
TURN_SECRET = strong_secret()
BASE = (
    "platform.clientSideRender=true",
    *API_CIDR,
    "gateway.existingSecret=voiceplane-app",
    f"livekit.apiSecret={LK_SECRET}",
    f"redis.password={REDIS_PW}",
    # SIP needs LiveKit's Redis routing, which livekit-server takes as literals.
    "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
    f"livekit-server.livekit.redis.password={REDIS_PW}",
    "sip.enabled=true",
)
SIP = "voiceplane-livekit-sip"


def _sip(*sets: str) -> list[dict]:
    return render(*sets, base=BASE)


def _pod(docs: list[dict]) -> dict:
    return find(docs, "Deployment", SIP)["spec"]["template"]["spec"]


def _config(docs: list[dict]) -> dict:
    return yaml.safe_load(env(container(docs, SIP))["SIP_CONFIG_BODY"]["value"])


def _netpol_ports(docs: list[dict], name: str) -> list[dict]:
    spec = find(docs, "NetworkPolicy", name)["spec"]
    return [p for rule in spec["ingress"] for p in rule["ports"]]


# ---------------------------------------------------------------- images


def test_component_images_use_repository_tag_digest_and_pull_policy() -> None:
    digest = "sha256:" + "b" * 64
    coturn = ("coturn.enabled=true", f"coturn.sharedSecret={TURN_SECRET}")
    docs = _sip(*coturn)
    assert container(docs, SIP)["image"] == "livekit/sip:v1.25.0"
    assert container(docs, SIP)["imagePullPolicy"] == "IfNotPresent"
    assert container(docs, "voiceplane-coturn")["image"] == "coturn/coturn:4.19.2"
    assert container(docs, "voiceplane-coturn")["imagePullPolicy"] == "IfNotPresent"

    docs = _sip(
        *coturn,
        f"sip.image.digest={digest}",
        "sip.image.pullPolicy=Always",
        "coturn.image.repository=mirror.example/coturn",
        "coturn.image.tag=4.19.3",
    )
    assert container(docs, SIP)["image"] == f"livekit/sip:v1.25.0@{digest}"
    assert container(docs, SIP)["imagePullPolicy"] == "Always"
    assert container(docs, "voiceplane-coturn")["image"] == "mirror.example/coturn:4.19.3"

    # platform.mirrorRegistry rewrites both, like every other image.
    docs = _sip(
        *coturn,
        "platform.mirrorRegistry=registry.corp/m",
        "valkey.image.registry=registry.corp/m",
        "livekit-server.image.repository=registry.corp/m/livekit/livekit-server",
    )
    assert container(docs, SIP)["image"] == "registry.corp/m/livekit/sip:v1.25.0"
    assert container(docs, "voiceplane-coturn")["image"] == "registry.corp/m/coturn/coturn:4.19.2"

    render_error("sip.image.tag=", base=BASE, message="sip.image.repository and sip.image.tag")


def test_old_image_and_sip_keys_name_their_replacements() -> None:
    coturn = ("coturn.enabled=true", f"coturn.sharedSecret={TURN_SECRET}")
    render_error(*coturn, "coturn.image=coturn/coturn:4.19.2", base=BASE,
                 message="coturn.image is now a map")  # fmt: skip
    render_error(*coturn, "coturn.imageDigest=sha256:abc", base=BASE,
                 message="coturn.imageDigest moved to coturn.image.digest")  # fmt: skip
    msg = render_error("livekitSip.enabled=true", base=BASE, message="livekitSip moved to sip")
    for new in (
        "sip.replicaCount",
        "sip.podHostNetwork",
        "sip.sip.rtp_port",
        "sip.service.nodePort",
    ):
        assert new in msg


# ---------------------------------------------------------------- config pass-through


def test_sip_config_is_passed_through_with_chart_owned_connection_settings() -> None:
    docs = _sip("sip.sip.max_active_calls=25", "sip.sip.logging.level=debug")
    cfg = _config(docs)
    assert cfg["max_active_calls"] == 25
    assert cfg["logging"] == {"level": "debug"}
    assert cfg["sip_port"] == 5060 and cfg["rtp_port"] == "10000-10100"
    assert cfg["health_port"] == 8080 and cfg["prometheus_port"] == 9090
    # Owned by the chart. The bridge reads the API key/secret from the Secret-backed env
    # (livekit/sip config.go NewConfig), so they are not in the config text at all.
    assert cfg["ws_url"] == "ws://voiceplane-livekit-server.voiceplane-system.svc.cluster.local:80"
    assert "api_key" not in cfg and "api_secret" not in cfg
    e = env(container(docs, SIP))
    assert e["LIVEKIT_API_KEY"]["valueFrom"]["secretKeyRef"]
    assert e["LIVEKIT_API_SECRET"]["valueFrom"]["secretKeyRef"]
    assert cfg["redis"]["address"] == "voiceplane-valkey.voiceplane-system.svc.cluster.local:6379"
    assert cfg["redis"]["password"] == "$(REDIS_PASSWORD)"
    body = env(container(docs, SIP))["SIP_CONFIG_BODY"]["value"]
    assert REDIS_PW not in body and LK_SECRET not in body

    for key in ("api_key", "api_secret", "ws_url", "redis.address"):
        render_error(f"sip.sip.{key}=x", base=BASE, message="is set by this chart")


def test_sip_ports_follow_the_config() -> None:
    docs = _sip("sip.sip.sip_port_listen=5080", "sip.sip.rtp_port=20000-20200")
    c = container(docs, SIP)
    assert {(p["name"], p["containerPort"]) for p in c["ports"]} >= {
        ("sip-udp", 5080),
        ("sip-tcp", 5080),
    }
    svc = find(docs, "Service", SIP)["spec"]
    # The announced port stays sip_port; traffic goes to the port the bridge listens on.
    assert {(p["port"], p["targetPort"]) for p in svc["ports"]} == {
        (5060, "sip-udp"),
        (5060, "sip-tcp"),
    }
    ports = _netpol_ports(docs, SIP)
    assert {"protocol": "UDP", "port": 20000, "endPort": 20200} in ports
    assert {"protocol": "UDP", "port": 5080} in ports

    render_error("sip.sip.rtp_port=abc", base=BASE, message="must be a port range")
    render_error("sip.sip.rtp_port=200-100", base=BASE, message="is not a valid port range")


# ---------------------------------------------------------------- health, metrics, lifecycle


def test_sip_health_and_metrics() -> None:
    docs = _sip()
    c = container(docs, SIP)
    # Readiness follows the health endpoint (429 under load, 503 draining: out of the Service);
    # liveness never does, so a busy or draining bridge is not restarted mid-call.
    assert "startupProbe" not in c
    assert {"name": "health", "containerPort": 8080, "protocol": "TCP"} in c["ports"]
    assert c["readinessProbe"] == {"httpGet": {"path": "/", "port": "health"},
                                   "initialDelaySeconds": 2, "periodSeconds": 5,
                                   "failureThreshold": 3}  # fmt: skip
    assert c["livenessProbe"]["tcpSocket"] == {"port": "sip-tcp"}
    metrics = find(docs, "Service", f"{SIP}-metrics")
    assert metrics["metadata"]["labels"]["voiceplane.io/metrics"] == "true"
    assert metrics["spec"]["type"] == "ClusterIP"
    assert metrics["spec"]["ports"] == [{"name": "metrics", "port": 9090, "targetPort": "metrics"}]
    # The public SIP Service never carries health or metrics.
    assert {p["name"] for p in find(docs, "Service", SIP)["spec"]["ports"]} == {
        "sip-udp",
        "sip-tcp",
    }
    assert {"protocol": "TCP", "port": 9090} in _netpol_ports(docs, SIP)

    docs = _sip("sip.sip.health_port=0", "sip.sip.prometheus_port=0")
    c = container(docs, SIP)
    assert "startupProbe" not in c
    assert c["readinessProbe"]["tcpSocket"] == {"port": "sip-tcp"}
    assert {p["name"] for p in c["ports"]} == {"sip-udp", "sip-tcp"}
    assert not [d for d in docs if d["metadata"]["name"] == f"{SIP}-metrics"]
    assert {"protocol": "TCP", "port": 9090} not in _netpol_ports(docs, SIP)


def test_sip_probes_can_be_overridden() -> None:
    docs = _sip(
        "sip.readinessProbe.tcpSocket.port=sip-tcp",
        "sip.livenessProbe.exec.command[0]=/bin/check",
    )
    c = container(docs, SIP)
    assert c["readinessProbe"] == {"tcpSocket": {"port": "sip-tcp"}}
    assert c["livenessProbe"] == {"exec": {"command": ["/bin/check"]}}


def test_sip_drains_calls_and_rolls_out_on_host_network() -> None:
    docs = _sip()
    deploy = find(docs, "Deployment", SIP)
    pod = _pod(docs)
    assert pod["terminationGracePeriodSeconds"] == 3600
    assert "strategy" not in deploy["spec"]
    annotations = deploy["spec"]["template"]["metadata"]["annotations"]
    assert annotations["sidecar.istio.io/inject"] == "false"
    assert annotations["linkerd.io/inject"] == "disabled"

    # A surge pod could not bind the node's SIP port while the old one drains. With one replica,
    # Recreate keeps helm --wait waiting for the new pod (maxUnavailable: 1 would not).
    docs = _sip("sip.podHostNetwork=true")
    assert find(docs, "Deployment", SIP)["spec"]["strategy"] == {"type": "Recreate"}
    docs = _sip("sip.podHostNetwork=true", "sip.replicaCount=3")
    assert find(docs, "Deployment", SIP)["spec"]["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
    }
    docs = _sip("sip.podHostNetwork=true", "sip.deploymentStrategy.type=RollingUpdate")
    assert find(docs, "Deployment", SIP)["spec"]["strategy"] == {"type": "RollingUpdate"}


def test_sip_service_and_pod_settings() -> None:
    docs = _sip(
        "sip.replicaCount=2",
        "sip.service.type=NodePort",
        "sip.service.nodePort=30560",
        "sip.service.annotations.service\\.beta\\.kubernetes\\.io/aws-load-balancer-type=nlb",
        "sip.podSecurityContext.runAsUser=20001",
    )
    assert find(docs, "Deployment", SIP)["spec"]["replicas"] == 2
    svc = find(docs, "Service", SIP)
    assert svc["metadata"]["annotations"] == {
        "service.beta.kubernetes.io/aws-load-balancer-type": "nlb"
    }
    assert {p["nodePort"] for p in svc["spec"]["ports"]} == {30560}
    assert _pod(docs)["securityContext"]["runAsUser"] == 20001
    assert _pod(docs)["topologySpreadConstraints"]


# ---------------------------------------------------------------- host network and Valkey


def _valkey_ip_rules(docs: list[dict]) -> list[dict]:
    spec = find(docs, "NetworkPolicy", "voiceplane-valkey")["spec"]
    return [r for r in spec["ingress"] if any("ipBlock" in p for p in r.get("from", []))]


def test_host_network_cidrs_admit_host_network_redis_clients_on_the_redis_port_only() -> None:
    cidrs = ("networkPolicy.hostNetworkCidrs[0]=172.18.0.0/16",
             "networkPolicy.hostNetworkCidrs[1]=10.244.0.1/32")  # fmt: skip
    # Host-network SIP without the list: no ipBlock peer in the Helm policy (the operator's
    # discovered-address policies cover it; see the hostNetworkDiscovery tests below).
    assert _valkey_ip_rules(_sip("sip.podHostNetwork=true")) == []
    # A leftover list opens nothing while every Redis client runs in the pod network.
    assert _valkey_ip_rules(_sip(*cidrs)) == []

    for host_net in ("sip.podHostNetwork=true", "livekit-server.podHostNetwork=true"):
        rules = _valkey_ip_rules(_sip(*cidrs, host_net))
        assert rules == [
            {
                "from": [
                    {"ipBlock": {"cidr": "172.18.0.0/16"}},
                    {"ipBlock": {"cidr": "10.244.0.1/32"}},
                ],
                "ports": [{"protocol": "TCP", "port": 6379}],
            }
        ]


def test_livekit_server_rolls_out_without_surging_its_host_ports() -> None:
    # livekit-server always binds its RTC ports as hostPorts: a surge pod would stay Pending on
    # every node that already runs LiveKit, so pods are replaced one at a time.
    spec = find(_sip(), "Deployment", "voiceplane-livekit-server")["spec"]
    assert spec["strategy"] == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
    }


def _cidr_rules(docs: list[dict], cidr: str) -> dict[tuple[str, str], list[dict]]:
    """(policy, ingress|egress) -> ports of each rule that lists ``cidr`` as a peer."""
    found: dict[tuple[str, str], list[dict]] = {}
    for d in docs:
        if d["kind"] != "NetworkPolicy":
            continue
        for direction, key in (("ingress", "from"), ("egress", "to")):
            for rule in d["spec"].get(direction, []):
                if any(p.get("ipBlock", {}).get("cidr") == cidr for p in rule.get(key, [])):
                    found[(d["metadata"]["name"], direction)] = rule.get("ports", [])
    return found


def test_host_network_cidrs_stand_in_for_host_network_livekit_and_sip_on_their_ports() -> None:
    cidr = "172.20.0.0/16"
    lk_ports = [
        {"protocol": "TCP", "port": 7880},
        {"protocol": "TCP", "port": 7881},
        {"protocol": "UDP", "port": 7882},
        {"protocol": "UDP", "port": 50000, "endPort": 50100},
    ]
    sip_ports = [
        {"protocol": "UDP", "port": 5060},
        {"protocol": "TCP", "port": 5060},
    ]
    with_cidr = f"networkPolicy.hostNetworkCidrs[0]={cidr}"
    # Pod network: the list opens nothing.
    assert _cidr_rules(_sip(with_cidr), cidr) == {}

    # Host-network LiveKit: its clients reach it, and its webhooks reach the gateway, on the
    # same ports as the pod-selector rules (never all ports on the node).
    rules = _cidr_rules(_sip(with_cidr, "livekit-server.podHostNetwork=true"), cidr)
    assert rules == {
        ("voiceplane-valkey", "ingress"): [{"protocol": "TCP", "port": 6379}],
        ("voiceplane-gateway-ingress", "ingress"): [{"protocol": "TCP", "port": 8000}],
        ("voiceplane-gateway-egress", "egress"): [{"protocol": "TCP", "port": 7880}],
        ("voiceplane-livekit-sip", "egress"): lk_ports,
        ("voiceplane-agents-isolation", "egress"): lk_ports,
    }

    # Host-network SIP: the gateway and agents reach it on the SIP (and RTP) ports only.
    rules = _cidr_rules(_sip(with_cidr, "sip.podHostNetwork=true"), cidr)
    assert rules == {
        ("voiceplane-valkey", "ingress"): [{"protocol": "TCP", "port": 6379}],
        ("voiceplane-gateway-egress", "egress"): sip_ports,
        ("voiceplane-agents-isolation", "egress"): [
            *sip_ports,
            {"protocol": "UDP", "port": 10000, "endPort": 10100},
        ],
    }


def test_sip_service_keeps_the_carrier_address() -> None:
    # Local: no kube-proxy SNAT, so the bridge sees the carrier's IP (trunk IP allow-lists).
    def etp(*sets: str) -> str | None:
        return find(_sip(*sets), "Service", SIP)["spec"].get("externalTrafficPolicy")

    assert etp() == "Local"  # default type LoadBalancer
    assert etp("sip.service.type=NodePort") == "Local"
    assert etp("sip.service.type=ClusterIP") is None
    assert etp("sip.service.externalTrafficPolicy=Cluster") == "Cluster"


# ------------------------------------------------- host network: operator-discovered addresses

OPERATOR = "voiceplane-operator"
CLUSTER_ROLE = "voiceplane-voiceplane-system-operator-cluster"
# Operator-owned policy (skeleton) -> the Helm policy whose hostNetworkCidrs rule it mirrors.
_SKELETON_TWIN = {
    "voiceplane-host-network-gateway": {
        "ingress": "voiceplane-gateway-ingress",
        "egress": "voiceplane-gateway-egress",
    },
    "voiceplane-host-network-valkey": {"ingress": "voiceplane-valkey"},
    "voiceplane-host-network-livekit-sip": {"egress": "voiceplane-livekit-sip"},
    "voiceplane-host-network-livekit-egress": {"egress": "voiceplane-livekit-egress"},
    "voiceplane-host-network-coturn": {"egress": "voiceplane-coturn"},
    "voiceplane-agents-host-network": {"egress": "voiceplane-agents-isolation"},
}


def _skeletons(docs: list[dict]) -> dict:
    import json

    value = env(container(docs, OPERATOR))["VOICEPLANE_HOST_NETWORK_POLICIES_JSON"]["value"]
    return json.loads(value)


def _skeleton_ports(skel: dict) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    for s in [*skel.get("release", []), *([skel["tenant"]] if skel.get("tenant") else [])]:
        for direction in ("ingress", "egress"):
            for rule in s.get(direction, []):
                assert rule["ports"], "a skeleton rule without ports would open every port"
                assert set(rule) == {"ports"}, "skeletons carry no peers; the operator adds them"
                twin = _SKELETON_TWIN[s["name"]][direction]
                out.setdefault((twin, direction), []).extend(rule["ports"])
    return out


def _rules_of(docs: list[dict], kind: str) -> list[dict]:
    return [r for d in docs if d["kind"] == kind for r in d.get("rules", [])]


def test_discovery_is_off_while_livekit_and_sip_use_the_pod_network() -> None:
    docs = _sip()
    assert _skeletons(docs) == {}
    cluster_rules = find(docs, "ClusterRole", CLUSTER_ROLE)["rules"]
    assert not any("nodes" in r["resources"] for r in cluster_rules)
    # The operator may still delete its own policies, by name only, so switching discovery off
    # removes them (left behind they would keep isolating the pods they select).
    role = find(docs, "Role", "voiceplane-operator-host-network")["rules"]
    assert role == [
        {
            "apiGroups": ["networking.k8s.io"],
            "resources": ["networkpolicies"],
            "resourceNames": [
                "voiceplane-host-network-gateway",
                "voiceplane-host-network-valkey",
                "voiceplane-host-network-livekit-sip",
                "voiceplane-host-network-livekit-egress",
                "voiceplane-host-network-coturn",
            ],
            "verbs": ["delete"],
        }
    ]
    tenant = find(docs, "ClusterRole", "voiceplane-voiceplane-system-operator-tenant")["rules"]
    assert [r for r in tenant if r["resources"] == ["networkpolicies"]] == [
        {
            "apiGroups": ["networking.k8s.io"],
            "resources": ["networkpolicies"],
            "resourceNames": ["voiceplane-agents-host-network"],
            "verbs": ["delete"],
        }
    ]
    # Also with networkPolicy off: the operator then removes what it created earlier.
    assert _skeletons(_sip("networkPolicy.enabled=false")) == {}
    off = _sip("sip.podHostNetwork=true", "networkPolicy.hostNetworkDiscovery.enabled=false")
    assert _skeletons(off) == {}


def test_discovered_policies_mirror_the_host_network_cidr_rules() -> None:
    # Same pods, directions and ports as the static networkPolicy.hostNetworkCidrs rules.
    cidr = "172.20.0.0/16"
    with_all = (
        "livekit-server.podHostNetwork=true",
        "coturn.enabled=true",
        "coturn.existingSecret=voiceplane-coturn",
        "egress.enabled=true",
        f"egress.egress.api_secret={LK_SECRET}",
        f"egress.egress.redis.password={REDIS_PW}",
        "egress.egress.storage.gcp.bucket=recordings",
    )
    # coturn reaches LiveKit only with allowClusterPeers, in both paths.
    with_peers = (*with_all, "coturn.allowClusterPeers=true")
    cases = [
        ("sip.podHostNetwork=true",),
        ("livekit-server.podHostNetwork=true",),
        with_all,
        with_peers,
    ]
    for host_net in cases:
        skel = _skeletons(_sip(*host_net))
        assert skel["tenant"]["name"] == "voiceplane-agents-host-network"
        assert skel["tenant"]["podSelector"] == {
            "matchLabels": {"app.kubernetes.io/managed-by": "voiceplane-operator"}
        }
        static = _cidr_rules(_sip(*host_net, f"networkPolicy.hostNetworkCidrs[0]={cidr}"), cidr)
        assert _skeleton_ports(skel) == static
    names = {s["name"] for s in skel["release"]}  # the last case: with_peers
    assert {"voiceplane-host-network-coturn", "voiceplane-host-network-livekit-egress"} <= names
    no_peers = {s["name"] for s in _skeletons(_sip(*with_all))["release"]}
    assert "voiceplane-host-network-coturn" not in no_peers


def test_discovery_grants_node_reads_and_writes_to_its_own_policies_only() -> None:
    docs = _sip("sip.podHostNetwork=true")
    cluster_rules = find(docs, "ClusterRole", CLUSTER_ROLE)["rules"]
    assert {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]} in cluster_rules
    assert {
        "apiGroups": ["cilium.io"],
        "resources": ["ciliumnodes"],
        "verbs": ["get", "list"],
    } in cluster_rules
    # No cluster-wide NetworkPolicy writes.
    assert all(
        set(r["verbs"]) <= {"get", "list", "watch"}
        for r in cluster_rules
        if "networkpolicies" in r["resources"]
    )
    role = find(docs, "Role", "voiceplane-operator-host-network")["rules"]
    named = [r for r in role if r["resources"] == ["networkpolicies"] and "resourceNames" in r]
    assert named[0]["verbs"] == ["get", "update", "delete"]
    # create cannot be limited by name in RBAC: the admission policy limits it.
    vap = find(
        docs, "ValidatingAdmissionPolicy", "voiceplane-voiceplane-system-operator-host-network"
    )
    expr = vap["spec"]["validations"][0]["expression"]
    assert '"voiceplane-agents-host-network"' in expr and '"voiceplane-host-network-valkey"' in expr
    assert "voiceplane-agents-isolation" not in expr
    assert vap["spec"]["matchConditions"][0]["expression"].endswith(
        '"system:serviceaccount:voiceplane-system:voiceplane-operator"'
    )
    no_vap = _sip(
        "sip.podHostNetwork=true", "rbac.admissionPolicy.enabled=false", *GUARD_OFF
    )
    assert not [
        d
        for d in no_vap
        if d["kind"] == "ValidatingAdmissionPolicy" and "host-network" in d["metadata"]["name"]
    ]


def test_without_network_policy_only_the_tenant_policy_is_discovered() -> None:
    # The gateway isolates tenant agents even with networkPolicy.enabled=false (the static
    # hostNetworkCidrs reach it too), so they still need the node addresses of a host-network
    # LiveKit/SIP. The release namespace then has no policies; one from the operator would
    # isolate the pods it selects, so it only keeps the right to delete them.
    docs = _sip(
        "networkPolicy.enabled=false",
        "livekit-server.podHostNetwork=true",
        "sip.podHostNetwork=true",
    )
    skel = _skeletons(docs)
    assert "release" not in skel
    assert skel["tenant"]["name"] == "voiceplane-agents-host-network"
    assert len(skel["tenant"]["egress"]) == 2  # LiveKit, SIP
    cluster_rules = find(docs, "ClusterRole", CLUSTER_ROLE)["rules"]
    assert {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get", "list"]} in cluster_rules
    tenant = find(docs, "ClusterRole", "voiceplane-voiceplane-system-operator-tenant")["rules"]
    assert [r["verbs"] for r in tenant if r["resources"] == ["networkpolicies"]] == [
        ["create"],
        ["get", "update", "delete"],
    ]
    role = find(docs, "Role", "voiceplane-operator-host-network")["rules"]
    assert [r["verbs"] for r in role] == [["delete"]]
    assert find(
        docs, "ValidatingAdmissionPolicy", "voiceplane-voiceplane-system-operator-host-network"
    )
