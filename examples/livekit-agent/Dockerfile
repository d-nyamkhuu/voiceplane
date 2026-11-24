# syntax=docker/dockerfile:1
# Stage 1: Build virtual environment with uv
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build
COPY packages/common /build/packages/common
COPY packages/runner /build/packages/runner

RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv /app/.venv && \
    uv pip install --python /app/.venv/bin/python /build/packages/common /build/packages/runner

# Stage 2: Minimal non-root runtime
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update && \
    apt-get install -y --no-install-recommends libsndfile1 && \
    rm -rf /var/lib/apt/lists/* && \
    groupadd -g 10001 appgroup && \
    useradd -u 10001 -g appgroup -m -d /home/appuser -s /usr/sbin/nologin appuser

WORKDIR /app
# Code and virtualenv stay root-owned and read-only for the runtime user (UID 10001).
COPY --from=builder /app/.venv /app/.venv
COPY examples/livekit-agent/bot.py /app/bot.py
RUN chmod -R a+rX,go-w /app

USER 10001:10001
EXPOSE 8080

ENTRYPOINT ["pipecat-k8s-runner"]
CMD ["--bot", "bot:bot", "--host", "0.0.0.0", "--port", "8080"]
