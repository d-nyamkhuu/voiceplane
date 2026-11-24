FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY packages/common /app/packages/common
COPY packages/operator /app/packages/operator

RUN pip install --upgrade pip && \
    pip install /app/packages/common /app/packages/operator

EXPOSE 9090

ENTRYPOINT ["kopf", "run", "-A", "--liveness=http://0.0.0.0:8081/healthz", "-m", "pipecat_k8s_operator.main"]
