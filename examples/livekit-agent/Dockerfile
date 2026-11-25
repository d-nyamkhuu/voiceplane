# syntax=docker/dockerfile:1
# A bot image is the runner base plus the bot module. Build from the repository root after the
# runner-base image (make docker-build or deploy/kind/scripts/kind-up.sh build it first):
#   docker build --build-arg RUNNER_BASE=pipecat-k8s/runner-base:dev -f examples/livekit-agent/Dockerfile .
ARG RUNNER_BASE=pipecat-k8s/runner-base:dev
FROM ${RUNNER_BASE}

# Root-owned and read-only for the runtime user (UID 10001), like the rest of /app.
COPY --chmod=0644 examples/livekit-agent/bot.py /app/bot.py
USER 10001:10001
