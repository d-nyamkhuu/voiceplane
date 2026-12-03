# Stage 1: Build React SPA
FROM node:25-alpine@sha256:bdf2cca6fe3dabd014ea60163eca3f0f7015fbd5c7ee1b0e9ccb4ced6eb02ef4 AS builder
WORKDIR /build
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --ignore-scripts
COPY dashboard/index.html dashboard/tsconfig.json dashboard/vite.config.ts ./
COPY dashboard/public ./public
COPY dashboard/src ./src
RUN npm run build

# Stage 2: Official unprivileged NGINX serving SPA + proxying API/WS to Gateway
FROM nginx/nginx-unprivileged:1.30-alpine@sha256:637c35e46af7bc0dd3d3bcf7162e004e13ab3b370fde7cd416e2ac410b5a985a

# Pull Alpine security fixes the upstream image tag has not been rebuilt with yet (e.g. libxml2),
# then drop back to the image's numeric unprivileged UID (101) so runAsNonRoot stays satisfied.
USER root
RUN apk upgrade --no-cache
USER 101

# Only these variables are substituted by the image's envsubst entrypoint; nginx's own $vars
# are left untouched. Empty defaults keep the literal ${...} out of the rendered config.
ENV GATEWAY_UPSTREAM=http://voiceplane-gateway:8000 \
    VOICEPLANE_PROXY_SHARED_SECRET="" \
    VOICEPLANE_CSP_CONNECT_SRC="" \
    NGINX_ENVSUBST_FILTER="^(GATEWAY_UPSTREAM|VOICEPLANE_PROXY_SHARED_SECRET|VOICEPLANE_CSP_CONNECT_SRC)$" \
    NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx

# Templates are rendered by /docker-entrypoint.d/20-envsubst-on-templates.sh into
# NGINX_ENVSUBST_OUTPUT_DIR/<relative path> (conf.d/ for the server, snippets/ for includes,
# which are therefore not auto-included at http level).
COPY dashboard/nginx.conf.template /etc/nginx/templates/conf.d/default.conf.template
COPY dashboard/security-headers.conf.template /etc/nginx/templates/snippets/security-headers.conf.template
COPY dashboard/proxy-gateway.conf.template /etc/nginx/templates/snippets/proxy-gateway.conf.template
COPY --from=builder /build/dist /usr/share/nginx/html

EXPOSE 8080
