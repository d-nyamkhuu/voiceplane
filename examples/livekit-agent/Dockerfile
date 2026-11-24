FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends libsndfile1 && \
    rm -rf /var/lib/apt/lists/*

COPY packages/common /tmp/packages/common
COPY packages/runner /tmp/packages/runner
RUN pip install --upgrade pip && \
    pip install /tmp/packages/common /tmp/packages/runner && \
    rm -rf /tmp/packages

COPY examples/livekit-agent/bot.py /app/bot.py

EXPOSE 8080

ENTRYPOINT ["pipecat-k8s-runner"]
CMD ["--bot", "bot:bot", "--host", "0.0.0.0", "--port", "8080"]
