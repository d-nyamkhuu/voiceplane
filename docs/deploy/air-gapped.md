# Air-gapped install

To run completely offline without pulling from Docker Hub, GHCR, or public registries:

```yaml
platform:
  mirrorRegistry: "registry.internal.corp/voiceplane-mirror"
global:
  imagePullSecrets: ["internal-registry-creds"]
# The dependency charts' images are not rewritten: the render asks for each one.
valkey:
  image:
    registry: "registry.internal.corp/voiceplane-mirror"
livekit-server:
  image:
    repository: "registry.internal.corp/voiceplane-mirror/livekit/livekit-server"

gateway:
  # Allow outbound calls to on-prem LLM/STT/TTS/webhook hosts
  allowedInternalHosts: "vllm.internal.corp,whisper.internal.corp"

networkPolicy:
  # Allow agent pods to reach internal inference/PBX CIDRs (keep narrow, e.g. /32)
  allowedEgressCidrs:
    - "10.50.10.25/32"
  gatewayAllowedEgressCidrs:
    - "10.50.10.25/32"
```

Setting `platform.mirrorRegistry` rewrites this chart's images (Gateway, Operator, Dashboard, Runner base, Coturn, LiveKit SIP). It also passes `VOICEPLANE_DEFAULT_IMAGE_REGISTRY` to the Operator, so tenant agent pod images are transparently mirrored too. The dependency charts' images are configured in their own sections (`valkey.image`, `livekit-server.image`, `egress.image`, `postgresql.image`), and the render fails until the Valkey and livekit-server images point at the mirror.
