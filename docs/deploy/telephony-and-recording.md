# SIP, recording and TURN

## LiveKit SIP Trunking (`sip.enabled: true`)
Deploys `livekit/sip` wired to LiveKit and Redis on port `5060` + RTP range `10000-10100` (`sip.sip.sip_port` / `sip.sip.rtp_port`; `sip.sip` takes any other option of livekit/sip's `config.yaml`) for inbound/outbound PSTN calls (Twilio, Telnyx, Asterisk, FreeSWITCH). Manage inbound trunks, outbound trunks, dispatch rules, and outbound dialouts via the Dashboard (`SIP & Telephony`) or API: `/v1/sip/trunks` and `/v1/sip/outbound-trunks` require `admin`+ for the active namespace (`system_admin` cluster-wide), while `/v1/sip/dispatch-rules` and `/v1/agents/{name}/dialout` require `operator`+.

The SIP Service (`sip.service`, `LoadBalancer` by default, with `annotations` for your cloud's UDP load balancer; set `sip.service.splitProtocols: true` on GKE so UDP and TCP get separate single-protocol LoadBalancers) carries SIP signaling only, with `externalTrafficPolicy: Local` so the bridge sees the carrier's own address (trunk IP allow-lists depend on it). RTP goes to the pod itself, so a carrier or PBX outside the cluster needs `sip.podHostNetwork: true` (or routable pod IPs). On **GKE with Workload Identity** enabled, every node carries a fixed link-local metadata interface (`169.254.169.252/32`); when running `sip.podHostNetwork: true` with `sip.sip.use_external_ip: false` (private/VPC PBXs), set `sip.sip.local_net` to your node subnet (for example `"10.128.0.0/20"`) so `livekit/sip` binds the node's VPC IP instead of `169.254.169.252`. Tested with an external Asterisk behind MetalLB on kind: in the pod network the call dropped after about 8 seconds because the carrier's ACK went to the pod IP; with `sip.sip.nat_1_to_1_ip` set to the LoadBalancer address the call stayed up but the carrier's audio never reached the bridge. On the host network the call carried audio both ways and hung up cleanly. A rollout drains active calls for up to `sip.terminationGracePeriodSeconds` (3600). With `podHostNetwork` and one replica the chart uses `Recreate`; with more it rolls one pod at a time (`maxSurge: 0`), because a new pod cannot bind the node's SIP port while the old one drains. Set `sip.deploymentStrategy` to override. Readiness follows the bridge's health endpoint (`sip.sip.health_port`): above `max_cpu_utilization` (0.9 by default) it answers 429, and while draining 503, so the pod leaves the Service and new inbound INVITEs go to other replicas. With a single replica inbound calls fail until the load drops; LiveKit already refuses outbound calls to a loaded bridge (`503` from `CreateSIPParticipant`) whatever the probe. Liveness only checks the SIP port over TCP, so Kubernetes never restarts a busy or draining bridge. Override either with `sip.readinessProbe` / `sip.livenessProbe`, but never point liveness at the health endpoint.

## Opt-In Call Recording (`spec.observability.autoRecord` & `egress.enabled: true`)
Disabled by default, so no call audio is stored unless you opt in. Voiceplane supports two complementary opt-in recording modes:

1. **Transport-Agnostic Runner WAV Capture (`spec.observability.autoRecord: true` or `/start` `recordSession: true`):** Captures **16 kHz 16-bit mono** mixed caller + assistant WAV audio (capped at 20 MiB PCM / ~10.9 min per call in the runner; 25 MiB gateway upload limit) across **every** transport (LiveKit, SmallWebRTC, WebSocket, PSTN Telephony, SIP, Daily, MOQ) with in-browser playback and download via `GET /v1/sessions/{session_id}/recording/audio`. The runner uploads the WAV to the Gateway, which stores it in `gateway.recordingStorage` (the database keeps only metadata):
    - `backend: filesystem` (default) writes to `/data/recordings` on the Gateway pod. That is durable only as the SQLite PVC of a single replica.
    - `backend: s3` (any S3-compatible store) or `backend: gcs` (Google Cloud Storage, see above) is required with an external database or `gateway.replicas > 1`; otherwise `/data` is an `emptyDir` wiped on restart, or each replica serves only its own recordings. `productionGuard` refuses those combinations unless you set `gateway.recordingStorage.allowEphemeral: true` (only if you never record calls). For a private endpoint (MinIO, RustFS, Ceph), add its host to `gateway.allowedInternalHosts`.

    ```yaml
    gateway:
      recordingStorage:
        backend: s3
        s3:
          bucket: my-voiceplane-recordings
          region: us-east-1
          endpoint: ""            # empty = AWS S3; set for an S3-compatible store
          prefix: recordings
          existingSecret: recordings-s3-creds   # AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY
    ```
2. **Cloud Bucket Archival via LiveKit Egress (`egress.enabled: true`):** Streams LiveKit room recordings directly to S3 or GCS through the [official egress chart](https://github.com/livekit/livekit-helm). Prefer IRSA / Workload Identity through `egress.serviceAccount.annotations` (this chart renders that ServiceAccount, without a mounted token; when configured for GCS without static credentials, the chart's egress NetworkPolicy allows only the GKE metadata server ports `169.254.169.252:987-988` and `169.254.169.254:80`). Static keys (`access_key` / `secret`, `credentials_json`) would sit in the egress ConfigMap:

```yaml
egress:
  enabled: true
  egress:
    api_secret: "<the LiveKit API secret>"      # literal, must match livekit.apiSecret
    redis:
      address: voiceplane-valkey:6379
      password: "<the redis password>"          # literal, must match redis.password
    storage:
      s3:
        bucket: my-voiceplane-recordings
        region: us-east-1
  serviceAccount:
    annotations:
      eks.amazonaws.com/role-arn: arn:aws:iam::123456789012:role/voiceplane-egress
livekit-server:
  livekit:
    redis:
      address: voiceplane-valkey:6379
      password: "<the redis password>"
```

Trigger audited recordings per session via `POST /v1/sessions/{session_id}/recording/start` and `/recording/{egress_id}/stop`.

## Bundled TURN Relay (`coturn.enabled: true`)
Deploys `coturn` configured with `use-auth-secret` (REST API ephemeral credentials — no static TURN user). The Gateway mints short-lived per-session TURN credentials (`VOICEPLANE_TURN_SHARED_SECRET`) for SmallWebRTC clients. Set `gateway.turn.urls` to your client-reachable `turn:`/`turns:` addresses.
