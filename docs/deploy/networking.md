# Networking

Voice media needs a direct path from clients to the media servers, and agent pods need tightly
scoped access to everything else. This page covers both: how WebRTC and SIP media reach the
cluster, and the NetworkPolicies the chart installs.

## Cloud WebRTC Networking Modes (A / B / C)

WebRTC media requires direct UDP reachability without symmetric kube-proxy port translation breaking ICE candidates. Choose one of three supported topologies depending on scale:

### Mode A: Single-Port UDP Mux + `LoadBalancer` *(Default — Recommended for EKS / GKE / AKS)*
By default, bundled LiveKit multiplexes all WebRTC ICE/RTP traffic onto a single UDP port (`7882/UDP`) plus TCP fallback (`7881/TCP`) exposed through a Kubernetes `LoadBalancer` Service:

```yaml
livekit:
  clientUrl: "wss://livekit.example.com"
  service:
    type: LoadBalancer # exposure Service: 7880/TCP, 7881/TCP and the 7882/UDP single-port mux
    splitProtocols: false # set true on GKE (GCP NLB rejects mixed TCP+UDP on one LoadBalancer)

livekit-server:
  livekit:
    rtc:
      use_external_ip: true
      tcp_port: 7881
      udp_port: 7882
```

This avoids opening wide ephemeral NodePort ranges on cloud load balancers while supporting hundreds of concurrent calls per SFU pod. On **GKE**, set `livekit.service.splitProtocols: true` (GCP's External Passthrough Network Load Balancer rejects mixed TCP+UDP Services): the chart then keeps TCP (`7880`, `7881`) on `<release>-livekit` and creates a separate UDP-only `<release>-livekit-udp` Service for `7882/UDP` (accepting extra `livekit.service.udpAnnotations`). The same `splitProtocols: true` option is available on `sip.service` (`<release>-livekit-sip` UDP + `<release>-livekit-sip-tcp` TCP) and `coturn.service` (`<release>-coturn` UDP + `<release>-coturn-tcp` TCP).

### Mode B: `hostNetwork: true` on Dedicated Media Nodes *(SIP / Coturn / Multi-Node LiveKit)*
When running **LiveKit SIP** (which requires a contiguous RTP UDP range such as `10000-20000/UDP`), **Coturn** TURN relays, or multi-node high-throughput **LiveKit** SFU pools, schedule media pods onto nodes with public Elastic/Static IPs using `hostNetwork: true` (`dnsPolicy: ClusterFirstWithHostNet` is set automatically):

```yaml
livekit-server:
  podHostNetwork: true
  livekit:
    rtc:
      use_external_ip: true

sip:
  enabled: true
  podHostNetwork: true

coturn:
  enabled: true
  hostNetwork: true
```

Most CNIs do not apply NetworkPolicy to host-network pods, so the policies the chart renders for these components are not enforced in Mode B. Protect the media nodes with cloud firewall / security-group rules. Their traffic also comes from, and is addressed to, the node, which the label-based policies do not match: a host-network SIP bridge (or livekit-server) could not reach the bundled Valkey, and a host-network livekit-server could not be reached by the gateway, agents, egress and SIP, nor send its webhooks to the gateway.

The operator handles this by default (`networkPolicy.hostNetworkDiscovery.enabled: true`). It reads every node's addresses and keeps extra NetworkPolicies that allow exactly those addresses, on the affected traffic's own ports only (Redis, LiveKit signaling and RTC, SIP/RTP, gateway webhooks). The addresses come from:

| Source | Covers |
|---|---|
| Node `InternalIP` | kindnet and other CNIs where host traffic keeps the node IP |
| Calico node annotations (`IPv4VXLANTunnelAddr`; also read, untested: `IPv4IPIPTunnelAddr`, WireGuard, IPv6) | Calico, where host traffic to a pod on another node leaves with the tunnel address |
| `CiliumNode` `spec.addresses` (`CiliumInternalIP`) | Cilium tunnel mode, where it leaves with `cilium_host`'s address |

The policies sit next to the chart's and the gateway's (NetworkPolicies add up), so neither is edited: `voiceplane-host-network-*` in the release namespace, owned by the operator Deployment, and `voiceplane-agents-host-network` in every tenant namespace (applied before a namespace's first agent pod starts). Nodes that join, leave or get a new tunnel address are picked up at the next resync (`networkPolicy.hostNetworkDiscovery.resyncSeconds`, 15 s), without a `helm upgrade`. A SIP or LiveKit pod that starts before then (right after host network is turned on, or on a node that just joined) cannot reach Valkey yet and restarts until the policies are in place. If the node list cannot be read, the last addresses stay; with no addresses there is no policy, never a rule open to every source. Adjacent addresses are merged into exact blocks (consecutive node IPs become one entry). With `networkPolicy.enabled: false` only the tenant policy is kept, since the gateway isolates agents either way and the release namespace then has no policies to add to. Turning discovery off makes the operator delete its policies. On `helm uninstall` the release-namespace ones go with the operator Deployment; the tenant ones stay in the tenant namespaces with the rest of what the gateway put there (the agents namespace keeps its isolation policy too, `helm.sh/resource-policy: keep`), and `kubectl delete networkpolicy -A -l voiceplane.io/host-network-peers=true` removes them. List them with `kubectl get networkpolicy -A -l voiceplane.io/host-network-peers=true`. Tested on 3-node kind clusters with kindnet, Calico 3.33 (VXLAN) and Cilium 1.20 (tunnel, `policyCIDRMatchMode: [nodes, pods]`), without `hostNetworkCidrs`: host-network SIP on a different node from Valkey, and host-network livekit-server plus SIP (enterprise E2E and two-way-audio SIP calls). After a node was deleted and re-registered with a new tunnel address / CiliumInternalIP, the policies followed and calls worked without a `helm upgrade`; with discovery off, SIP timed out reaching Redis. Also on kindnet: a namespace created through the gateway (`POST /v1/projects`) had its policy within seconds; with `networkPolicy.enabled: false` only the tenant policies stayed, the agents isolation policies stayed too, and agents and SIP calls kept working; after `helm uninstall` the release-namespace policies were garbage-collected and the tenant ones stayed. (kindnet matches a host-network pod by its labels, so there agents reach LiveKit even without the tenant policy.)

The operator then gains read access to Nodes, CiliumNodes and its own Deployment (the owner of the release-namespace policies; while it cannot be read, no policies are written or removed), and write access to these policies by name only (an admission policy limits create, which RBAC cannot restrict by name). Cilium also needs `policyCIDRMatchMode` to include `nodes`, a cluster-wide Cilium setting; without it Cilium ignores node addresses in any NetworkPolicy. Calico and Cilium always let a node's own host traffic into its local pods, so a single-node test does not show whether this works across nodes. Anything else running on a node's own network reaches those ports too (Redis keeps its password).

`networkPolicy.hostNetworkCidrs` adds static CIDRs to the same rules, rendered by Helm (also with `helm template`), alongside the discovered addresses or instead of them with `hostNetworkDiscovery.enabled: false`. A static list needs the node subnet plus, on Calico, each node's tunnel `/32` and, on Cilium, each node's `CiliumInternalIP` `/32`, and those change when nodes are replaced. The install notes warn when a component uses the host network with neither.

### Mode C: External LiveKit SFU or Non-LiveKit Transports (`livekit-server.enabled: false`)
If you use LiveKit Cloud, an existing dedicated SFU cluster, or run exclusively over SmallWebRTC/WHIP, WebSockets, Telephony Media Streams, or Daily, disable the bundled SFU and supply external credentials:

```yaml
# Option C1: External LiveKit Cloud / dedicated SFU (no in-cluster LiveKit Deployment)
livekit-server:
  enabled: false
livekit:
  clientUrl: "wss://your-project.livekit.cloud"
  internalUrl: "wss://your-project.livekit.cloud"
  apiKey: "APIxxxxxxxxxxxx"
  apiSecret: "<32+ char LiveKit secret>"

# Option C2: Pure SmallWebRTC / Daily / WebSocket / Telephony (no LiveKit keys needed)
livekit-server:
  enabled: false
```

## Network Policies

With `networkPolicy.enabled` (default) the release namespace is **default-deny** (`networkPolicy.defaultDeny: true`). Every bundled component has its own allow policy: gateway, operator, dashboard, livekit-sip and coturn, and, for the dependency charts' pods (matched by their chart's `app.kubernetes.io/name` and the release's `app.kubernetes.io/instance`), valkey (with its Sentinel and HAProxy pods), postgresql, livekit-server and egress. Media components accept traffic on their public ports from anywhere. Their egress reaches only the public internet, never private, metadata or reserved ranges, plus the in-cluster peers they need. LiveKit Egress may reach public HTTPS (S3/GCS) on TCP 443 only. PostgreSQL accepts only the gateway.

Private destinations must be listed explicitly:

- `networkPolicy.livekitSipAllowedEgressCidrs`: on-prem PBXs or SIP trunks in private ranges.
- `networkPolicy.livekitEgressAllowedEgressCidrs`: in-cluster or private S3-compatible storage (MinIO, RustFS).
- `networkPolicy.livekitAllowedEgressCidrs`: private WebRTC clients.
- `coturn.allowedPeerCidrs`: TURN relay peers, used when `coturn.allowClusterPeers` is true.

Any pod you add to the release namespace yourself needs its own NetworkPolicy, or set `networkPolicy.defaultDeny: false`. `helm test` pods get their own policy, and so does the pre-upgrade migrations Job (a hook NetworkPolicy created just before it).

`networkPolicy.apiServerCidrs` is required with `productionGuard`. The chart does not freeze render-time discovered API-server IPs into the gateway and operator policies, because a control-plane IP rotation (EKS, GKE, AKS) would then cut both off until the next upgrade. List the stable ranges: the control-plane endpoint subnet, or the private endpoint's CIDR, plus the `default/kubernetes` Service IP. If it is missing, the render fails and prints the addresses it discovered.

**GKE Dataplane V2 notes** (tested on 3-node GKE `v1.36` with Dataplane V2 + Workload Identity):

- **DNS:** GKE Dataplane V2 intercepts `kube-dns` queries via Cilium Local Redirect Policy and forwards them to `k8s-app: node-local-dns` pods in `kube-system`. The chart permits both `k8s-app: kube-dns` and `k8s-app: node-local-dns` (via `networkPolicy.dns.extraPodLabels`) on port 53 UDP/TCP out of the box.
- **`ipBlock` and in-cluster peers:** `networkPolicy.hostNetworkDiscovery` (`ipBlock` for node `InternalIP`s) works across nodes on GKE Dataplane V2. However, GKE's managed Cilium ignores `ipBlock` rules for in-cluster pod IPs, so if you need the gateway or SIP bridge to talk to workloads in another in-cluster namespace (such as an internal IdP or PBX pod), add a `NetworkPolicy` with a `namespaceSelector` / `podSelector` rather than listing the pod CIDR in `*AllowedEgressCidrs`.
