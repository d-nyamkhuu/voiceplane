"""NetworkPolicies that let host-network LiveKit / LiveKit SIP through the label-based policies.

A pod with ``hostNetwork: true`` sends from, and listens on, its node's address, which no
``podSelector`` matches. The chart describes which pods talk to such a component and on which
ports (``VOICEPLANE_HOST_NETWORK_POLICIES_JSON``, rule skeletons without peers); this module
discovers every node's addresses and keeps one extra NetworkPolicy per skeleton whose rules allow
exactly those addresses. NetworkPolicies add up, so the policies Helm and the gateway own are
never edited (the gateway would revert an edit and the operator's own isolation check would
then block agent pods).

Which address a node's host traffic carries depends on the CNI: the node IP (kindnet, native
routing), the VXLAN/IP-in-IP/WireGuard tunnel address (Calico) or the CiliumInternalIP (Cilium
tunnel mode). The union of all of them is allowed. A rule is never written without peers: a rule
with ports but no ``from``/``to`` would allow every source on those ports.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import aiohttp
from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_MANAGED_BY,
    LABEL_TENANT_NAMESPACE,
    MANAGED_BY_VALUE,
)

logger = logging.getLogger("voiceplane_operator.host_network")

# Keep in sync with voiceplane.hostNetworkTenantPolicyName in the chart.
HOST_NETWORK_TENANT_POLICY = "voiceplane-agents-host-network"
LABEL_HOST_NETWORK_POLICY = "voiceplane.io/host-network-peers"
# Namespace of the operator that owns a policy (cleanup never touches another release's).
LABEL_OWNER_NAMESPACE = "voiceplane.io/owner-namespace"
ANNOTATION_SPEC_HASH = "voiceplane.io/spec-hash"

# Node annotations carrying the address host traffic leaves a node with toward a remote pod.
NODE_ADDRESS_ANNOTATIONS = (
    "projectcalico.org/IPv4VXLANTunnelAddr",
    "projectcalico.org/IPv6VXLANTunnelAddr",
    "projectcalico.org/IPv4IPIPTunnelAddr",
    "projectcalico.org/IPv4WireguardInterfaceAddr",
    "projectcalico.org/IPv6WireguardInterfaceAddr",
    "network.cilium.io/ipv4-cilium-host",
    "network.cilium.io/ipv6-cilium-host",
)
# status.podIP of a host-network pod is the node's InternalIP.
NODE_ADDRESS_TYPES = frozenset({"InternalIP"})

# Errors a single API call can end with once every call carries a timeout (RES-1).
API_CALL_ERRORS: tuple[type[BaseException], ...] = (ApiException, TimeoutError, aiohttp.ClientError)
LIST_PAGE_SIZE = 500


def _describe(exc: BaseException) -> str:
    if isinstance(exc, ApiException):
        return f"{exc.status} {exc.reason}"
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _continue_token(page: Any) -> str | None:
    """The ``metadata.continue`` of a typed list object or of its JSON (dict) form."""
    if isinstance(page, dict):
        token = (page.get("metadata") or {}).get("continue")
    else:
        token = getattr(getattr(page, "metadata", None), "_continue", None)
    return token or None


async def list_all_pages(
    list_fn: Callable[..., Awaitable[Any]], *, request_timeout: float, **kwargs: Any
) -> list[Any]:
    """All pages of a LIST (HN-2): bounded responses instead of one huge one."""
    pages: list[Any] = []
    token: str | None = None
    while True:
        call_kwargs = dict(kwargs, limit=LIST_PAGE_SIZE, _request_timeout=request_timeout)
        if token:
            call_kwargs["_continue"] = token
        page = await list_fn(**call_kwargs)
        pages.append(page)
        token = _continue_token(page)
        if not token:
            return pages


def _page_items(page: Any) -> list[Any]:
    if isinstance(page, dict):
        return list(page.get("items") or [])
    return list(getattr(page, "items", None) or [])


def _host_cidr(value: Any) -> str | None:
    """``"10.0.0.5"`` or ``"10.0.0.5/16"`` -> ``"10.0.0.5/32"``; None for anything else."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ip = ipaddress.ip_address(value.strip().split("/", 1)[0])
    except ValueError:
        return None
    return f"{ip}/{ip.max_prefixlen}"


def node_addresses(node: dict[str, Any]) -> set[str]:
    """Host CIDRs (/32, /128) of one Node (API JSON form).

    Prefers ``InternalIP`` (the address kubelet assigns to host-network pods); falls back
    to ``ExternalIP`` only when a node reports no ``InternalIP`` (L-11).
    """
    internal: set[str] = set()
    external: set[str] = set()
    for addr in (node.get("status") or {}).get("addresses") or []:
        addr_type = addr.get("type")
        if addr_type in NODE_ADDRESS_TYPES and (cidr := _host_cidr(addr.get("address"))):
            internal.add(cidr)
        elif addr_type == "ExternalIP" and (cidr := _host_cidr(addr.get("address"))):
            external.add(cidr)
    out: set[str] = set(internal) if internal else set(external)
    annotations = (node.get("metadata") or {}).get("annotations") or {}
    for key in NODE_ADDRESS_ANNOTATIONS:
        if cidr := _host_cidr(annotations.get(key)):
            out.add(cidr)
    return out


def cilium_node_addresses(cilium_node: dict[str, Any]) -> set[str]:
    """Host CIDRs of one CiliumNode (spec.addresses: InternalIP, CiliumInternalIP, ...)."""
    out: set[str] = set()
    for addr in (cilium_node.get("spec") or {}).get("addresses") or []:
        if cidr := _host_cidr(addr.get("ip")):
            out.add(cidr)
    return out


def discover_cidrs(
    nodes: Iterable[dict[str, Any]], cilium_nodes: Iterable[dict[str, Any]] = ()
) -> set[str]:
    cidrs: set[str] = set()
    for node in nodes:
        cidrs |= node_addresses(node)
    for cn in cilium_nodes:
        cidrs |= cilium_node_addresses(cn)
    return cidrs


def collapse_cidrs(cidrs: Iterable[str]) -> list[str]:
    """Merge adjacent host addresses into exact covering blocks (same IPs, fewer ipBlocks:
    consecutive node IPs on large clusters), IPv4 first."""
    nets = []
    for c in set(cidrs):
        with contextlib.suppress(ValueError):
            nets.append(ipaddress.ip_network(c, strict=False))
    v4 = ipaddress.collapse_addresses(n for n in nets if n.version == 4)
    v6 = ipaddress.collapse_addresses(n for n in nets if n.version == 6)
    return [str(n) for n in [*v4, *v6]]


def _rules(skeleton_rules: Any, peer_key: str, peers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rules = []
    for rule in skeleton_rules or []:
        ports = (rule or {}).get("ports")
        # A rule without ports would open every port to the node addresses: skip it.
        if ports:
            rules.append({peer_key: peers, "ports": ports})
    return rules


def build_policy_spec(skeleton: dict[str, Any], cidrs: Iterable[str]) -> dict[str, Any] | None:
    """NetworkPolicy spec allowing ``cidrs`` on the skeleton's rules; None if nothing to allow.

    Every rule gets the node addresses as its only peers; with no addresses there is no policy
    (never a rule without peers, which would allow any source).
    """
    peers = [{"ipBlock": {"cidr": c}} for c in collapse_cidrs(cidrs)]
    if not peers or not skeleton.get("podSelector"):
        return None
    ingress = _rules(skeleton.get("ingress"), "from", peers)
    egress = _rules(skeleton.get("egress"), "to", peers)
    if not ingress and not egress:
        return None
    spec: dict[str, Any] = {"podSelector": skeleton["podSelector"], "policyTypes": []}
    if ingress:
        spec["policyTypes"].append("Ingress")
        spec["ingress"] = ingress
    if egress:
        spec["policyTypes"].append("Egress")
        spec["egress"] = egress
    if not all(rule.get("from") or rule.get("to") for rule in [*ingress, *egress]):
        raise RuntimeError("host-network NetworkPolicy rule without peers")
    return spec


def spec_hash(spec: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:32]


def build_policy(
    name: str,
    namespace: str,
    spec: dict[str, Any],
    owner_namespace: str,
    owner_references: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "name": name,
        "namespace": namespace,
        "labels": {
            LABEL_MANAGED_BY: MANAGED_BY_VALUE,
            LABEL_HOST_NETWORK_POLICY: "true",
            LABEL_OWNER_NAMESPACE: owner_namespace,
        },
        "annotations": {ANNOTATION_SPEC_HASH: spec_hash(spec)},
    }
    if owner_references:
        metadata["ownerReferences"] = owner_references
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": metadata,
        "spec": spec,
    }


def parse_skeletons(raw: Any) -> dict[str, Any]:
    """The chart's JSON ({} when discovery is off). Invalid input disables discovery."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.error("VOICEPLANE_HOST_NETWORK_POLICIES_JSON is invalid JSON; discovery is off")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _owner_uids(policy: Any) -> set[str]:
    return {o.uid for o in (policy.metadata.owner_references or [])}


class HostNetworkPolicySync:
    """Keeps the node-address policies in the release and tenant namespaces current."""

    def __init__(
        self,
        *,
        skeletons: dict[str, Any],
        release_namespace: str,
        operator_deployment: str | None,
        is_leader: Callable[[], bool],
        resync_seconds: float = 15.0,
        request_timeout: float = 15.0,
        max_parallel: int = 8,
    ) -> None:
        self.release = [s for s in skeletons.get("release") or [] if s.get("name")]
        tenant = skeletons.get("tenant") or {}
        self.tenant = tenant if tenant.get("podSelector") else None
        self.release_namespace = release_namespace
        self.operator_deployment = operator_deployment
        self.is_leader = is_leader
        self.resync_seconds = max(5.0, float(resync_seconds))
        self.cidrs: set[str] | None = None
        self._core = client.CoreV1Api()
        self._net = client.NetworkingV1Api()
        self._custom = client.CustomObjectsApi()
        self._apps = client.AppsV1Api()
        self._cilium_available = True
        self._owner_refs: list[dict[str, Any]] | None = None
        self.request_timeout = float(request_timeout)
        self.max_parallel = max(1, int(max_parallel))
        # Serializes full resync passes only. The per-agent pod-create path never takes it
        # (HN-1): it uses a per-namespace lock and a timeout instead.
        self._lock = asyncio.Lock()
        self._discover_lock = asyncio.Lock()
        self._ns_locks: dict[str, asyncio.Lock] = {}
        # Spec hash last confirmed in each tenant namespace, so the pod-create path does not
        # re-read the policy on every reconcile once it is in place.
        self._tenant_applied: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.release or self.tenant)

    def reset_cache(self) -> None:
        """Clear cached policy hashes and discovered CIDRs on leadership change (M-14)."""
        self._tenant_applied.clear()
        self.cidrs = None

    # ----------------------------------------------------------------- discovery

    async def discover(self) -> set[str] | None:
        """Current node addresses; None when they could not be read (keep the last set)."""
        try:
            pages = await list_all_pages(self._core.list_node, request_timeout=self.request_timeout)
        except API_CALL_ERRORS as exc:
            logger.warning("Could not list nodes for host-network policies: %s", _describe(exc))
            return None
        sanitize = self._core.api_client.sanitize_for_serialization
        node_dicts = [n for page in pages for n in sanitize(page).get("items", [])]
        cilium: list[dict[str, Any]] = []
        if self._cilium_available:
            try:
                cpages = await list_all_pages(
                    self._custom.list_cluster_custom_object,
                    request_timeout=self.request_timeout,
                    group="cilium.io",
                    version="v2",
                    plural="ciliumnodes",
                )
                cilium = [cn for page in cpages for cn in _page_items(page)]
            except ApiException as exc:
                if exc.status in (403, 404):
                    # No Cilium (or no RBAC for it): node addresses and annotations only.
                    self._cilium_available = False
                else:
                    logger.warning("Could not list CiliumNodes: %s", exc.reason)
                    return None
            except API_CALL_ERRORS as exc:
                logger.warning("Could not list CiliumNodes: %s", _describe(exc))
                return None
        return discover_cidrs(node_dicts, cilium)

    async def _owner_references(self) -> list[dict[str, Any]]:
        # The release-namespace policies go with the operator Deployment on helm uninstall.
        if self._owner_refs is None and self.operator_deployment:
            try:
                dep = await self._apps.read_namespaced_deployment(
                    name=self.operator_deployment,
                    namespace=self.release_namespace,
                    _request_timeout=self.request_timeout,
                )
                self._owner_refs = [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "Deployment",
                        "name": dep.metadata.name,
                        "uid": dep.metadata.uid,
                    }
                ]
            except API_CALL_ERRORS as exc:
                # Never write them ownerless: helm uninstall would then leave them behind. The
                # caller skips this pass (existing policies stay) and retries at the next resync.
                raise RuntimeError(
                    f"Could not read operator Deployment for ownerReferences: {_describe(exc)}"
                ) from exc
        return self._owner_refs or []

    # ------------------------------------------------------------------- desired

    async def _tenant_namespaces(self) -> list[str]:
        pages = await list_all_pages(
            self._core.list_namespace,
            request_timeout=self.request_timeout,
            label_selector=f"{LABEL_TENANT_NAMESPACE}=true",
        )
        return [
            ns.metadata.name
            for page in pages
            for ns in _page_items(page)
            if not (ns.status and ns.status.phase == "Terminating")
        ]

    async def _desired(self, cidrs: set[str]) -> dict[tuple[str, str], dict[str, Any]]:
        desired: dict[tuple[str, str], dict[str, Any]] = {}
        owners = await self._owner_references() if self.release else []
        for skel in self.release:
            spec = build_policy_spec(skel, cidrs)
            if spec is not None:
                desired[(self.release_namespace, skel["name"])] = build_policy(
                    skel["name"], self.release_namespace, spec, self.release_namespace, owners
                )
        if self.tenant is not None:
            spec = build_policy_spec(self.tenant, cidrs)
            if spec is not None:
                for ns in await self._tenant_namespaces():
                    desired[(ns, HOST_NETWORK_TENANT_POLICY)] = build_policy(
                        HOST_NETWORK_TENANT_POLICY, ns, spec, self.release_namespace
                    )
        return desired

    # --------------------------------------------------------------------- apply

    async def _apply(self, body: dict[str, Any], existing: Any | None) -> bool:
        """Create or update one policy; only writes when its content changed. True when the
        live policy matches ``body`` afterwards."""
        ns, name = body["metadata"]["namespace"], body["metadata"]["name"]
        if existing is None:
            if not self.is_leader():  # HN-3: re-check right before every write
                return False
            try:
                await self._net.create_namespaced_network_policy(
                    namespace=ns, body=body, _request_timeout=self.request_timeout
                )
                logger.info("Created host-network NetworkPolicy %s/%s", ns, name)
                return True
            except ApiException as exc:
                if exc.status != 409:
                    raise
                existing = await self._net.read_namespaced_network_policy(
                    name=name, namespace=ns, _request_timeout=self.request_timeout
                )
        annotations = existing.metadata.annotations or {}
        labels = existing.metadata.labels or {}
        md = body["metadata"]
        if (
            annotations.get(ANNOTATION_SPEC_HASH) == md["annotations"][ANNOTATION_SPEC_HASH]
            and all(labels.get(k) == v for k, v in md["labels"].items())
            and _owner_uids(existing) == {o["uid"] for o in md.get("ownerReferences", [])}
        ):
            return True
        if not self.is_leader():
            return False
        body["metadata"]["resourceVersion"] = existing.metadata.resource_version
        try:
            await self._net.replace_namespaced_network_policy(
                name=name, namespace=ns, body=body, _request_timeout=self.request_timeout
            )
        except ApiException as exc:
            if exc.status == 409:
                # Another writer (the resync or the pod-create path) changed it since it was
                # read; whoever won wrote the same desired content or the next pass fixes it.
                logger.info("NetworkPolicy %s/%s changed concurrently; retrying later", ns, name)
                return False
            raise
        logger.info("Updated host-network NetworkPolicy %s/%s", ns, name)
        return True

    async def _owned_policies(self) -> dict[tuple[str, str], Any]:
        pages = await list_all_pages(
            self._net.list_network_policy_for_all_namespaces,
            request_timeout=self.request_timeout,
            label_selector=(
                f"{LABEL_HOST_NETWORK_POLICY}=true,{LABEL_OWNER_NAMESPACE}={self.release_namespace}"
            ),
        )
        return {
            (p.metadata.namespace, p.metadata.name): p for page in pages for p in _page_items(page)
        }

    async def _is_tenant_namespace(self, namespace: str) -> bool:
        """Return whether ``namespace`` is an active tenant-labeled namespace (M-14)."""
        read_ns = getattr(self._core, "read_namespace", None)
        if read_ns is None:
            return True
        try:
            ns_obj = await read_ns(name=namespace, _request_timeout=self.request_timeout)
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
        if ns_obj.status and ns_obj.status.phase == "Terminating":
            return False
        labels = (ns_obj.metadata.labels or {}) if ns_obj.metadata else {}
        return labels.get(LABEL_TENANT_NAMESPACE) == "true"

    async def sync_once(self) -> bool:
        """One reconcile pass (leader only). True when it completed."""
        if not self.is_leader():
            return False
        async with self._lock:
            if self.enabled:
                found = await self.discover()
                if found is not None:
                    if found != self.cidrs:
                        logger.info(
                            "Host-network node addresses: %s", ", ".join(sorted(found)) or "none"
                        )
                    self.cidrs = found
                if self.cidrs is None:
                    return False
            # M-14: list existing policies BEFORE desired namespaces so a policy created
            # concurrently by ensure_tenant_namespace for a brand-new namespace is never
            # misclassified in (existing - desired) and deleted.
            existing = await self._owned_policies()
            desired = await self._desired(self.cidrs or set()) if self.enabled else {}
            # HN-2: writes run in bounded parallel; _apply only writes changed policies.
            sem = asyncio.Semaphore(self.max_parallel)

            async def apply_one(key: tuple[str, str], body: dict[str, Any]) -> bool:
                async with sem:
                    try:
                        ok = await self._apply(body, existing.get(key))
                    except API_CALL_ERRORS as exc:
                        logger.warning(
                            "Could not apply NetworkPolicy %s/%s: %s", *key, _describe(exc)
                        )
                        return False
                    if ok and key[1] == HOST_NETWORK_TENANT_POLICY:
                        self._tenant_applied[key[0]] = body["metadata"]["annotations"][
                            ANNOTATION_SPEC_HASH
                        ]
                    return ok

            async def delete_one(key: tuple[str, str]) -> bool:
                async with sem:
                    if key[1] == HOST_NETWORK_TENANT_POLICY:
                        self._tenant_applied.pop(key[0], None)
                    if not self.is_leader():
                        return False
                    try:
                        await self._net.delete_namespaced_network_policy(
                            name=key[1], namespace=key[0], _request_timeout=self.request_timeout
                        )
                        logger.info("Deleted host-network NetworkPolicy %s/%s", *key)
                    except ApiException as exc:
                        if exc.status != 404:
                            logger.warning(
                                "Could not delete NetworkPolicy %s/%s: %s", *key, exc.reason
                            )
                            return False
                    except API_CALL_ERRORS as exc:
                        logger.warning(
                            "Could not delete NetworkPolicy %s/%s: %s", *key, _describe(exc)
                        )
                        return False
                    return True

            results = await asyncio.gather(
                *(apply_one(key, body) for key, body in desired.items()),
                *(delete_one(key) for key in existing.keys() - desired.keys()),
            )
            # Forget namespaces that are gone or no longer tenants: a namespace re-created under
            # the same name must get its policy again on the pod-create path, and per-namespace
            # locks must not grow unboundedly (M-14).
            current = {ns for ns, name in desired if name == HOST_NETWORK_TENANT_POLICY}
            for ns in list(self._tenant_applied):
                if ns not in current:
                    self._tenant_applied.pop(ns, None)
            for ns in list(self._ns_locks):
                if ns not in current and not self._ns_locks[ns].locked():
                    self._ns_locks.pop(ns, None)
            return all(results) and self.is_leader()

    async def ensure_tenant_namespace(self, namespace: str, timeout: float = 10.0) -> None:
        """Apply the tenant policy in ``namespace`` now (before agent pods start there).

        Runs on the per-agent pod-create path, so it never waits for a full resync pass
        (HN-1): it takes only a per-namespace lock, returns at once when this namespace's
        policy is already known to be current, and gives up after ``timeout`` seconds.
        """
        if self.tenant is None or not self.is_leader():
            return
        async with asyncio.timeout(timeout):
            lock = self._ns_locks.setdefault(namespace, asyncio.Lock())
            async with lock:
                if self.cidrs is None:
                    async with self._discover_lock:
                        if self.cidrs is None:
                            self.cidrs = await self.discover()
                spec = build_policy_spec(self.tenant, self.cidrs or set())
                if spec is None:
                    return
                body = build_policy(
                    HOST_NETWORK_TENANT_POLICY, namespace, spec, self.release_namespace
                )
                want = body["metadata"]["annotations"][ANNOTATION_SPEC_HASH]
                if self._tenant_applied.get(namespace) == want:
                    return
                # M-14: align with sync_once() so non-tenant-labeled or terminating namespaces
                # do not get a policy that sync_once() deletes 15s later.
                if not await self._is_tenant_namespace(namespace):
                    self._tenant_applied.pop(namespace, None)
                    return
                existing = None
                try:
                    existing = await self._net.read_namespaced_network_policy(
                        name=HOST_NETWORK_TENANT_POLICY,
                        namespace=namespace,
                        _request_timeout=self.request_timeout,
                    )
                except ApiException as exc:
                    if exc.status != 404:
                        raise
                if await self._apply(body, existing):
                    self._tenant_applied[namespace] = want

    async def run(self) -> None:
        """Resync loop. With discovery off, runs until one cleanup pass has completed."""
        while True:
            done = False
            try:
                done = await self.sync_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Host-network NetworkPolicy sync failed")
            if done and not self.enabled:
                return
            await asyncio.sleep(self.resync_seconds)

    async def close(self) -> None:
        for api in (self._core, self._net, self._custom, self._apps):
            with contextlib.suppress(Exception):
                await api.api_client.close()
