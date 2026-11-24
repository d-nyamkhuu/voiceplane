# Stage 1: Build React Dashboard
FROM node:22-alpine AS dashboard-builder
WORKDIR /build/dashboard
COPY dashboard/package.json dashboard/package-lock.json* ./
RUN npm install
COPY dashboard/ ./
RUN npm run build

# Stage 2: FastAPI Gateway + Bundled Dashboard
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIPECAT_DASHBOARD_DIST_DIR=/app/dashboard/dist

WORKDIR /app

COPY packages/common /app/packages/common
COPY packages/gateway /app/packages/gateway

RUN pip install --upgrade pip && \
    pip install /app/packages/common /app/packages/gateway

COPY --from=dashboard-builder /build/dashboard/dist /app/dashboard/dist

EXPOSE 8000

CMD ["uvicorn", "pipecat_k8s_gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
