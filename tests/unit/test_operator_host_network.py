"""Operator-maintained node-address NetworkPolicies for host-network LiveKit / LiveKit SIP."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_operator import host_network as hn
from voiceplane_operator.host_network import (
    ANNOTATION_SPEC_HASH,
    HOST_NETWORK_TENANT_POLICY,
    LABEL_HOST_NETWORK_POLICY,
    LABEL_OWNER_NAMESPACE,
    HostNetworkPolicySync,
    build_policy_spec,
    cilium_node_addresses,
    discover_cidrs,
    node_addresses,
    parse_skeletons,
)

RELEASE_NS = "voiceplane-system"
PORTS_REDIS = [{"protocol": "TCP", "port": 6379}]
PORTS_SIP = [{"protocol": "UDP", "port": 5060}, {"protocol": "TCP", "port": 5060}]
SKELETONS: dict[str, Any] = {
    "release": [
        {
            "name": "voiceplane-host-network-gateway",
            "podSelector": {"matchLabels": {"app.kubernetes.io/component": "gateway"}},
            "egress": [{"ports": PORTS_SIP}],
        },
        {
            "name": "voiceplane-host-network-valkey",
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "valkey"}},
            "ingress": [{"ports": PORTS_REDIS}],
        },
    ],
    "tenant": {
        "name": HOST_NETWORK_TENANT_POLICY,
        "podSelector": {"matchLabels": {"app.kubernetes.io/managed-by": "voiceplane-operator"}},
        "egress": [{"ports": PORTS_SIP}],
    },
}


def _node(ip: str, annotations: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "metadata": {"name": f"node-{ip}", "annotations": annotations or {}},
        "status": {
            "addresses": [
                {"type": "InternalIP", "address": ip},
                {"type": "Hostname", "address": f"node-{ip}"},
                {"type": "ExternalIP", "address": "203.0.113.9"},
            ]
        },
    }


# ------------------------------------------------------------------ discovery


def test_node_addresses_take_internal_ip_and_cni_tunnel_annotations() -> None:
    node = _node(
        "172.20.0.3",
        {
            "projectcalico.org/IPv4VXLANTunnelAddr": "10.244.12.0",
            "projectcalico.org/IPv4Address": "172.20.0.3/16",
            "network.cilium.io/ipv4-cilium-host": "10.0.1.75",
            "projectcalico.org/IPv6VXLANTunnelAddr": "fd00:10:244::1",
            "projectcalico.org/IPv4IPIPTunnelAddr": "not-an-ip",
        },
    )
    assert node_addresses(node) == {
        "172.20.0.3/32",
        "10.244.12.0/32",
        "10.0.1.75/32",
        "fd00:10:244::1/128",
    }


def test_cilium_node_addresses_include_the_cilium_internal_ip() -> None:
    cn = {
        "spec": {
            "addresses": [
                {"type": "InternalIP", "ip": "172.20.0.4"},
                {"type": "CiliumInternalIP", "ip": "10.0.2.13"},
            ]
        }
    }
    assert cilium_node_addresses(cn) == {"172.20.0.4/32", "10.0.2.13/32"}
    assert discover_cidrs([_node("172.20.0.3")], [cn]) == {
        "172.20.0.3/32",
        "172.20.0.4/32",
        "10.0.2.13/32",
    }


def test_parse_skeletons_disables_discovery_on_bad_input() -> None:
    assert parse_skeletons("") == {}
    assert parse_skeletons("{nope") == {}
    assert parse_skeletons("[1]") == {}
    assert parse_skeletons('{"tenant": {}}') == {"tenant": {}}


# --------------------------------------------------------------------- policy


def test_every_rule_gets_the_node_addresses_as_its_only_peers() -> None:
    skel = {
        "podSelector": {"matchLabels": {"a": "b"}},
        "ingress": [{"ports": PORTS_REDIS}],
        "egress": [{"ports": PORTS_SIP}],
    }
    spec = build_policy_spec(skel, ["10.0.0.2/32", "10.0.0.1/32", "10.0.0.1/32"])
    assert spec is not None
    peers = [{"ipBlock": {"cidr": "10.0.0.1/32"}}, {"ipBlock": {"cidr": "10.0.0.2/32"}}]
    assert spec == {
        "podSelector": {"matchLabels": {"a": "b"}},
        "policyTypes": ["Ingress", "Egress"],
        "ingress": [{"from": peers, "ports": PORTS_REDIS}],
        "egress": [{"to": peers, "ports": PORTS_SIP}],
    }


def test_adjacent_addresses_merge_into_exact_blocks() -> None:
    # Same addresses, fewer ipBlocks (large clusters): never wider than the input.
    cidrs = [f"10.0.0.{i}/32" for i in range(4, 8)] + ["10.0.0.9/32", "fd00::1/128", "fd00::/128"]
    assert hn.collapse_cidrs(cidrs) == ["10.0.0.4/30", "10.0.0.9/32", "fd00::/127"]
    skel = {"podSelector": {"matchLabels": {"a": "b"}}, "ingress": [{"ports": PORTS_REDIS}]}
    spec = build_policy_spec(skel, ["10.0.0.2/32", "10.0.0.3/32"])
    assert spec is not None and spec["ingress"][0]["from"] == [{"ipBlock": {"cidr": "10.0.0.2/31"}}]


def test_no_addresses_means_no_policy_never_an_open_rule() -> None:
    # A rule with ports but no peers would allow every source on those ports.
    skel = {"podSelector": {"matchLabels": {"a": "b"}}, "ingress": [{"ports": PORTS_REDIS}]}
    assert build_policy_spec(skel, []) is None


def test_rules_without_ports_are_dropped() -> None:
    # Peers without ports would open every port to the node addresses.
    skel = {"podSelector": {"matchLabels": {"a": "b"}}, "ingress": [{}, {"ports": []}]}
    assert build_policy_spec(skel, ["10.0.0.1/32"]) is None
    skel["egress"] = [{"ports": PORTS_SIP}]
    spec = build_policy_spec(skel, ["10.0.0.1/32"])
    assert spec is not None and spec["policyTypes"] == ["Egress"] and "ingress" not in spec


# ------------------------------------------------------------------- sync loop


def _api_error(status: int) -> ApiException:
    return ApiException(status=status, reason=f"HTTP {status}")


class FakeCluster:
    """In-memory nodes, namespaces and NetworkPolicies behind the client calls the sync uses."""

    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = [_node("172.20.0.2"), _node("172.20.0.5")]
        self.cilium_nodes: list[dict[str, Any]] | None = None  # None: CRD absent
        self.namespaces: dict[str, str] = {"voiceplane-agents": "Active", "tenant-a": "Active"}
        self.policies: dict[tuple[str, str], dict[str, Any]] = {}
        self.fail_nodes = False
        self.fail_deployment = False
        self.calls: list[str] = []
        self._rv = 0

    # CoreV1Api
    async def list_node(self, **_kw: Any) -> Any:
        if self.fail_nodes:
            raise _api_error(500)
        return {"items": copy.deepcopy(self.nodes)}

    async def list_namespace(self, label_selector: str, **_kw: Any) -> Any:
        assert label_selector == "voiceplane.io/tenant=true"
        return SimpleNamespace(
            items=[
                SimpleNamespace(metadata=SimpleNamespace(name=n), status=SimpleNamespace(phase=p))
                for n, p in self.namespaces.items()
            ]
        )

    # CustomObjectsApi
    async def list_cluster_custom_object(
        self, group: str, version: str, plural: str, **_kw: Any
    ) -> Any:
        if self.cilium_nodes is None:
            raise _api_error(404)
        return {"items": self.cilium_nodes}

    # AppsV1Api
    async def read_namespaced_deployment(self, name: str, namespace: str, **_kw: Any) -> Any:
        if self.fail_deployment:
            raise _api_error(503)
        return SimpleNamespace(metadata=SimpleNamespace(name=name, uid="dep-uid"))

    # NetworkingV1Api
    def _obj(self, body: dict[str, Any]) -> Any:
        md = body["metadata"]
        return SimpleNamespace(
            metadata=SimpleNamespace(
                name=md["name"],
                namespace=md["namespace"],
                labels=md.get("labels"),
                annotations=md.get("annotations"),
                resource_version=md.get("resourceVersion"),
                owner_references=[
                    SimpleNamespace(uid=o["uid"]) for o in md.get("ownerReferences", [])
                ]
                or None,
            )
        )

    async def list_network_policy_for_all_namespaces(self, label_selector: str, **_kw: Any) -> Any:
        want = dict(kv.split("=") for kv in label_selector.split(","))
        items = [
            self._obj(b)
            for b in self.policies.values()
            if all((b["metadata"].get("labels") or {}).get(k) == v for k, v in want.items())
        ]
        return SimpleNamespace(items=items)

    async def read_namespaced_network_policy(self, name: str, namespace: str, **_kw: Any) -> Any:
        if (namespace, name) not in self.policies:
            raise _api_error(404)
        return self._obj(self.policies[(namespace, name)])

    async def create_namespaced_network_policy(
        self, namespace: str, body: dict[str, Any], **_kw: Any
    ) -> None:
        key = (namespace, body["metadata"]["name"])
        if key in self.policies:
            raise _api_error(409)
        self.calls.append(f"create {namespace}/{key[1]}")
        self._rv += 1
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = str(self._rv)
        self.policies[key] = stored

    async def replace_namespaced_network_policy(
        self, name: str, namespace: str, body: dict[str, Any], **_kw: Any
    ) -> None:
        assert body["metadata"]["resourceVersion"] == self.policies[(namespace, name)][
            "metadata"
        ].get("resourceVersion")
        self.calls.append(f"replace {namespace}/{name}")
        self._rv += 1
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = str(self._rv)
        self.policies[(namespace, name)] = stored

    async def delete_namespaced_network_policy(self, name: str, namespace: str, **_kw: Any) -> None:
        self.calls.append(f"delete {namespace}/{name}")
        if self.policies.pop((namespace, name), None) is None:
            raise _api_error(404)


def _sync(
    cluster: FakeCluster, skeletons: dict[str, Any] | None = None, leader: bool = True
) -> HostNetworkPolicySync:
    sync = HostNetworkPolicySync(
        skeletons=copy.deepcopy(SKELETONS if skeletons is None else skeletons),
        release_namespace=RELEASE_NS,
        operator_deployment="voiceplane-operator",
        is_leader=lambda: leader,
        resync_seconds=5,
    )
    cluster.api_client = SimpleNamespace(sanitize_for_serialization=lambda obj: obj)  # type: ignore[attr-defined]
    sync._core = sync._net = sync._custom = sync._apps = cluster  # type: ignore[assignment]
    return sync


def _cidrs(policy: dict[str, Any]) -> list[str]:
    rules = policy["spec"].get("ingress", []) + policy["spec"].get("egress", [])
    return sorted(
        {p["ipBlock"]["cidr"] for r in rules for p in r.get("from", []) + r.get("to", [])}
    )


async def test_sync_creates_policies_in_release_and_every_tenant_namespace() -> None:
    cluster = FakeCluster()
    assert await _sync(cluster).sync_once()
    assert set(cluster.policies) == {
        (RELEASE_NS, "voiceplane-host-network-gateway"),
        (RELEASE_NS, "voiceplane-host-network-valkey"),
        ("voiceplane-agents", HOST_NETWORK_TENANT_POLICY),
        ("tenant-a", HOST_NETWORK_TENANT_POLICY),
    }
    gw = cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]
    assert _cidrs(gw) == ["172.20.0.2/32", "172.20.0.5/32"]
    assert gw["metadata"]["labels"][LABEL_HOST_NETWORK_POLICY] == "true"
    assert gw["metadata"]["labels"][LABEL_OWNER_NAMESPACE] == RELEASE_NS
    # Release-namespace policies go with the operator Deployment on uninstall.
    assert gw["metadata"]["ownerReferences"][0]["uid"] == "dep-uid"
    assert (
        "ownerReferences"
        not in cluster.policies[("tenant-a", HOST_NETWORK_TENANT_POLICY)]["metadata"]
    )


async def test_sync_follows_nodes_joining_and_leaving() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster)
    await sync.sync_once()
    cluster.calls.clear()
    await sync.sync_once()
    assert cluster.calls == []  # unchanged: no writes

    cluster.nodes.append(_node("172.20.0.4", {"projectcalico.org/IPv4VXLANTunnelAddr": "10.9.0.1"}))
    cluster.nodes = [n for n in cluster.nodes if "172.20.0.2" not in n["metadata"]["name"]]
    await sync.sync_once()
    assert len([c for c in cluster.calls if c.startswith("replace")]) == 4
    for policy in cluster.policies.values():
        assert _cidrs(policy) == ["10.9.0.1/32", "172.20.0.4/31"]  # .4 + .5 merged


async def test_sync_uses_cilium_node_addresses_when_the_crd_exists() -> None:
    cluster = FakeCluster()
    cip = {"type": "CiliumInternalIP", "ip": "10.0.0.7"}
    cluster.cilium_nodes = [{"spec": {"addresses": [cip]}}]
    await _sync(cluster).sync_once()
    valkey = cluster.policies[(RELEASE_NS, "voiceplane-host-network-valkey")]
    assert "10.0.0.7/32" in _cidrs(valkey)


async def test_a_failed_node_listing_keeps_the_last_addresses() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster)
    await sync.sync_once()
    cluster.fail_nodes = True
    cluster.calls.clear()
    await sync.sync_once()
    assert cluster.calls == []
    assert len(cluster.policies) == 4


async def test_a_failed_first_listing_writes_nothing() -> None:
    cluster = FakeCluster()
    cluster.fail_nodes = True
    assert not await _sync(cluster).sync_once()
    assert cluster.policies == {}


async def test_no_ownerless_release_policy_when_the_deployment_cannot_be_read() -> None:
    # An ownerless policy would outlive helm uninstall; skip the pass and retry instead.
    cluster = FakeCluster()
    cluster.fail_deployment = True
    sync = _sync(cluster)
    with pytest.raises(RuntimeError, match="ownerReferences"):
        await sync.sync_once()
    assert cluster.policies == {}
    cluster.fail_deployment = False
    assert await sync.sync_once()
    gw = cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]
    assert gw["metadata"]["ownerReferences"][0]["uid"] == "dep-uid"


async def test_a_policy_missing_its_owner_reference_gets_it_back() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster)
    await sync.sync_once()
    del cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]["metadata"][
        "ownerReferences"
    ]
    cluster.calls.clear()
    await sync.sync_once()
    assert cluster.calls == ["replace voiceplane-system/voiceplane-host-network-gateway"]
    gw = cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]
    assert gw["metadata"]["ownerReferences"][0]["uid"] == "dep-uid"


async def test_drift_is_corrected_and_stale_policies_are_removed() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster)
    await sync.sync_once()
    gw = cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]
    gw["spec"]["egress"][0]["to"].append({"ipBlock": {"cidr": "0.0.0.0/0"}})
    gw["metadata"]["annotations"][ANNOTATION_SPEC_HASH] = "tampered"
    del cluster.namespaces["tenant-a"]
    cluster.calls.clear()
    await sync.sync_once()
    assert "replace voiceplane-system/voiceplane-host-network-gateway" in cluster.calls
    assert "delete tenant-a/voiceplane-agents-host-network" in cluster.calls
    assert _cidrs(cluster.policies[(RELEASE_NS, "voiceplane-host-network-gateway")]) == [
        "172.20.0.2/32",
        "172.20.0.5/32",
    ]


async def test_terminating_namespaces_are_skipped() -> None:
    cluster = FakeCluster()
    cluster.namespaces["tenant-gone"] = "Terminating"
    await _sync(cluster).sync_once()
    assert ("tenant-gone", HOST_NETWORK_TENANT_POLICY) not in cluster.policies


async def test_cleanup_only_touches_this_releases_policies() -> None:
    cluster = FakeCluster()
    await _sync(cluster).sync_once()
    other = copy.deepcopy(cluster.policies[("tenant-a", HOST_NETWORK_TENANT_POLICY)])
    other["metadata"]["namespace"] = "tenant-b"
    other["metadata"]["labels"][LABEL_OWNER_NAMESPACE] = "other-release"
    cluster.policies[("tenant-b", HOST_NETWORK_TENANT_POLICY)] = other

    off = _sync(cluster, skeletons={})
    assert not off.enabled
    await off.run()  # returns after one completed cleanup pass
    assert set(cluster.policies) == {("tenant-b", HOST_NETWORK_TENANT_POLICY)}


async def test_followers_write_nothing() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster, leader=False)
    assert not await sync.sync_once()
    await sync.ensure_tenant_namespace("tenant-a")
    assert cluster.policies == {}


async def test_new_tenant_namespace_gets_its_policy_before_the_first_agent_pod() -> None:
    cluster = FakeCluster()
    sync = _sync(cluster)
    await sync.ensure_tenant_namespace("tenant-new")
    policy = cluster.policies[("tenant-new", HOST_NETWORK_TENANT_POLICY)]
    assert _cidrs(policy) == ["172.20.0.2/32", "172.20.0.5/32"]
    cluster.calls.clear()
    await sync.ensure_tenant_namespace("tenant-new")
    assert cluster.calls == []


async def test_no_nodes_means_no_policies(monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = FakeCluster()
    cluster.nodes = []
    await _sync(cluster).sync_once()
    assert cluster.policies == {}
    assert hn.build_policy_spec(SKELETONS["tenant"], set()) is None


def test_external_ip_only_node_fallback() -> None:
    ext_only_node = {
        "metadata": {"name": "vps-node", "annotations": {}},
        "status": {
            "addresses": [
                {"type": "Hostname", "address": "vps-node"},
                {"type": "ExternalIP", "address": "198.51.100.42"},
            ]
        },
    }
    assert node_addresses(ext_only_node) == {"198.51.100.42/32"}

    # When InternalIP IS present, ExternalIP is still NOT added.
    both_node = {
        "metadata": {"name": "cloud-node", "annotations": {}},
        "status": {
            "addresses": [
                {"type": "InternalIP", "address": "10.20.0.5"},
                {"type": "ExternalIP", "address": "198.51.100.42"},
            ]
        },
    }
    assert node_addresses(both_node) == {"10.20.0.5/32"}
    assert hn.discover_cidrs([ext_only_node, both_node]) == {"198.51.100.42/32", "10.20.0.5/32"}
