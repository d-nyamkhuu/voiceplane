# syntax=docker/dockerfile:1
# First-party Python images. Build from the repository root, selecting the image with --target:
#   docker build --target gateway     -t voiceplane/gateway:dev     -f deploy/docker/python.Dockerfile .
#   docker build --target operator    -t voiceplane/operator:dev    -f deploy/docker/python.Dockerfile .
#   docker build --target runner-base -t voiceplane/runner-base:dev -f deploy/docker/python.Dockerfile .
# Bot images build on runner-base (see examples/livekit-agent/Dockerfile).

# ---------------------------------------------------------------- virtualenvs (uv.lock reproducible)
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /build
COPY pyproject.toml uv.lock /build/
COPY packages/common/pyproject.toml /build/packages/common/pyproject.toml
COPY packages/gateway/pyproject.toml /build/packages/gateway/pyproject.toml
COPY packages/operator/pyproject.toml /build/packages/operator/pyproject.toml
COPY packages/runner/pyproject.toml /build/packages/runner/pyproject.toml
COPY packages/cli/pyproject.toml /build/packages/cli/pyproject.toml

FROM builder AS gateway-venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package voiceplane-gateway
COPY packages/common /build/packages/common
COPY packages/gateway /build/packages/gateway
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package voiceplane-gateway

FROM builder AS operator-venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package voiceplane-operator
COPY packages/common /build/packages/common
COPY packages/operator /build/packages/operator
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package voiceplane-operator

FROM builder AS runner-venv
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-workspace --package voiceplane-runner
COPY packages/common /build/packages/common
COPY packages/runner /build/packages/runner
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable --package voiceplane-runner

# ---------------------------------------------------------------- minimal non-root runtimes
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    HF_HOME=/tmp/.cache/huggingface \
    NUMBA_CACHE_DIR=/tmp/.cache/numba \
    PATH="/app/.venv/bin:$PATH"

# tini runs as PID 1 so the app is not: the kernel drops a SIGTERM sent to PID 1 before the app
# has installed its handler (e.g. a pod deleted while Python is still importing), which would
# leave the pod running until terminationGracePeriodSeconds. tini forwards signals and reaps.
# `apt-get upgrade` pulls Debian security fixes the upstream python:3.12-slim tag has not been
# rebuilt with yet, so the release Trivy gate (fixable HIGH/CRITICAL) is not blocked by them.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends tini ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd -g 10001 appgroup && \
    useradd -u 10001 -g appgroup -m -d /home/appuser -s /usr/sbin/nologin appuser

WORKDIR /app

FROM runtime AS gateway
# Code and virtualenv stay root-owned and read-only for the runtime user (UID 10001).
COPY --from=gateway-venv /app/.venv /app/.venv
RUN chmod -R a+rX,go-w /app
USER 10001:10001
EXPOSE 8000
ENTRYPOINT ["tini", "--"]
CMD ["uvicorn", "voiceplane_gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM runtime AS operator
COPY --from=operator-venv /app/.venv /app/.venv
RUN chmod -R a+rX,go-w /app
USER 10001:10001
EXPOSE 9090
ENTRYPOINT ["tini", "--", "kopf", "run", "-A", "--liveness=http://0.0.0.0:8081/healthz", "-m", "voiceplane_operator.main"]

FROM runtime AS runner-base
RUN apt-get update && \
    apt-get install -y --no-install-recommends libsndfile1 libgomp1 libopus0 ffmpeg && \
    rm -rf /var/lib/apt/lists/*
COPY --from=runner-venv /app/.venv /app/.venv
RUN chmod -R a+rX,go-w /app
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["tini", "--", "voiceplane-runner"]
CMD ["--bot", "bot:bot", "--host", "0.0.0.0", "--port", "8080"]
