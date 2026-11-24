# pipecat-kubernetes

An open-source, 100% self-hosted Kubernetes platform for deploying, scaling, and operating real-time [Pipecat](https://github.com/pipecat-ai/pipecat) voice and multimodal AI agents—bringing **Pipecat Enterprise** capabilities into your own cluster with **LiveKit** as a first-class transport alongside Daily, WebSockets, Telephony (Twilio/Telnyx/Plivo/Exotel), and SmallWebRTC.

## Features

- **Pre-Warmed Pod Pools (`minAgents`) & Model Pre-Warming (`prewarm()`):** Keeps idle pods booted with VAD/turn models pre-loaded in RAM for sub-200ms session claims, with automatic background warm-buffer replenishment and scale-to-zero (`minAgents = 0`).
- **Pod-per-Session Isolation & Zero-Downtime Rolling Draining:** Custom Python Kubernetes Operator (`kopf` + `kubernetes-asyncio`) manages Pods via an explicit FSM (`pending → warm → active → draining → terminated`). Rolling deploys recycle warm pods immediately while letting active calls finish cleanly without mid-call disconnects.
- **Pipecat Cloud-Compatible API + LiveKit Extension:** Drop-in `POST /v1/public/{agent}/start`, per-session HTTP proxy `/v1/public/{agent}/sessions/{id}/{path}`, generic WebSockets `/ws/session/{id}`, telephony Media Streams (`/ws/twilio`, `/ws/telnyx`, `/ws/plivo`, `/ws/exotel`), SmallWebRTC SDP routing, and native LiveKit room/JWT provisioning (`createLiveKitRoom: true`).
- **Cluster-Local Secrets & Security:** Secrets live natively as Kubernetes `Secret` objects in `pipecat-agents` (never leave your VPC), paired with NetworkPolicies, RBAC, and one-time HMAC WebSocket tokens.
- **Full-Stack Tooling Included:** Python Runner shim (`pipecat-k8s-runner`), Typer CLI (`pipecat-k8s`, `pcc-deploy.toml` compatible), React + Vite Control Plane Dashboard with a live in-browser **LiveKit & WebSocket Voice Playground**, Helm chart, Prometheus metrics, Grafana dashboard, and OpenTelemetry tracing wiring.

## Quickstart (Local `kind` Cluster)

```bash
# 1. Create kind cluster, build images, and install Helm chart (Operator, Gateway+UI, Redis, LiveKit)
make kind-up

# 2. Run end-to-end verification (warm pool, LiveKit /start, session proxy, zero-downtime drain)
make kind-e2e

# 3. Open the Control Plane Dashboard & Live Voice Playground
open http://localhost:8000
```

## Development & Tests

```bash
make install
make test
make lint
make dashboard-build
make helm-lint
```
