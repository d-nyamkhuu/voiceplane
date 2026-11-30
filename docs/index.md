---
title: Real-time voice AI agents on your own Kubernetes
hide:
  - toc
---

<div class="vp-hero" markdown>

<p class="vp-eyebrow">Open source · Self-hosted · Kubernetes</p>

# Run real-time voice AI agents on your own Kubernetes

<p class="vp-lead">Voiceplane is a control plane and data plane for <a href="https://github.com/pipecat-ai/pipecat">Pipecat</a> voice and multimodal agents. It keeps pre-warmed pods ready for every call, routes sessions over LiveKit, WebRTC, WebSockets, telephony and SIP, and drains calls cleanly through every rollout.</p>

[Deploy to production](deployment.md){ .md-button .md-button--primary }
[Read the architecture](architecture.md){ .md-button }

</div>

```bash title="Install the chart from GHCR"
helm upgrade --install voiceplane oci://ghcr.io/d-nyamkhuu/charts/voiceplane \
  --version 0.2.0 --namespace voiceplane-system --create-namespace -f values-prod.yaml
```

Tagged releases publish signed images to `ghcr.io/d-nyamkhuu/voiceplane/*`. To try it on a laptop instead, follow the [local `kind` quickstart](https://github.com/d-nyamkhuu/voiceplane#quickstart-local-kind-cluster) in the README.

## Start here

<div class="grid cards" markdown>

-   :lucide-server-cog:{ .lg } __Deploy to production__

    ---

    Hardened Helm installs, `productionGuard`, PostgreSQL, existing Secrets, Gateway API, air-gapped mirroring, SIP and Egress.

    [Production deployment :lucide-arrow-right:](deployment.md)

-   :lucide-radio-tower:{ .lg } __Write a bot__

    ---

    Package a Pipecat bot with `voiceplane-runner`, pre-warm its models, and connect clients over LiveKit, Daily, WebSocket, telephony, WebRTC, SIP or MOQ.

    [Bots & transports :lucide-arrow-right:](bots-and-transports.md)

-   :lucide-layers:{ .lg } __Understand the design__

    ---

    How the gateway, operator and runner split the work, how a call claims a warm pod, and how rollouts drain without dropping calls.

    [Architecture :lucide-arrow-right:](architecture.md)

</div>

## Reference

<div class="grid cards" markdown>

-   :lucide-terminal:{ .lg } __CLI & `voiceplane.toml`__

    ---

    Every `voiceplane` command, the project file schema, output modes and CI usage.

    [CLI reference :lucide-arrow-right:](cli.md)

-   :lucide-file-code-2:{ .lg } __API & CRD__

    ---

    The `VoiceAgent` resource, compute profiles, `/v1/*` and `/auth/*` endpoints, data-plane routes and webhook payloads.

    [API & CRD reference :lucide-arrow-right:](api-and-crd.md)

-   :lucide-shield-check:{ .lg } __Security & multi-tenancy__

    ---

    Roles, OIDC, SAML, SCIM, tenant namespaces and quotas, network and admission policies, HMAC signing and audit logs.

    [Security guide :lucide-arrow-right:](security-and-auth.md)

</div>

## What you get

- **Warm pod pools.** Idle pods boot with `pipecat-ai` and the Silero VAD/turn models already loaded. A call claims one with a conditional pod-label patch, so the pool needs no external state, and pools refill on their own or scale to zero.
- **One pod per call, zero-downtime rollouts.** A `kopf` operator moves `VoiceAgent` pods through `pending → warm → active → draining → terminated`. Rolling updates recycle warm pods at once and let live calls finish.
- **Pipecat client compatibility.** Drop-in `POST /v1/public/{agent}/start`, a per-session HTTP proxy, WebSockets, SmallWebRTC/WHIP, and LiveKit room and token provisioning.
- **Dialing, transfers and recording.** Outbound PSTN and SIP calls, cold and warm transfers, DTMF, and opt-in recordings with playback in the dashboard.
- **Enterprise controls.** OIDC and SAML sign-in, SCIM provisioning, role-based access, isolated tenant namespaces, per-pod HMAC keys, immutable audit logs and signed webhooks.

![Voiceplane system architecture](assets/architecture.svg)

## Dashboard

![Voiceplane dashboard overview](assets/screenshots/overview.png){ .vp-shots }

<div class="grid vp-shots" markdown>

![Agents and pre-warmed pod pools](assets/screenshots/agents-pools.png)

![Call session timeline viewer](assets/screenshots/sessions-timeline.png)

![In-browser voice playground](assets/screenshots/voice-playground.png)

![AI providers and cluster-local secrets](assets/screenshots/ai-providers.png)

</div>
