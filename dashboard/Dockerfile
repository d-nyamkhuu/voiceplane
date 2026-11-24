# Stage 1: Build React SPA
FROM node:24-alpine AS builder
WORKDIR /build
COPY dashboard/package.json dashboard/package-lock.json* ./
RUN npm ci || npm install
COPY dashboard/ ./
RUN npm run build

# Stage 2: Official unprivileged NGINX serving SPA + proxying API/WS to Gateway
FROM nginx/nginx-unprivileged:1.30-alpine

ENV GATEWAY_UPSTREAM=http://pipecat-gateway:8000 \
    NGINX_ENVSUBST_FILTER=GATEWAY_UPSTREAM

COPY dashboard/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=builder /build/dist /usr/share/nginx/html

EXPOSE 8080
