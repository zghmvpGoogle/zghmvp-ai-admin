# syntax=docker/dockerfile:1.10
# 前端构建 + Nginx 生产边缘代理镜像：隐藏 sourcemap 不进入运行镜像，配合 read_only 运行（S7A-P1 / #130）

ARG NPM_REGISTRY=https://registry.npmmirror.com
ARG VITE_SENTRY_DSN=""
ARG VITE_APP_RELEASE="dev"

# ---------------------------------------------------------------------------
# Stage 1: 前端构建（vite build 产出 sourcemap: 'hidden'）
# ---------------------------------------------------------------------------
FROM node:26.14.0-bookworm-slim@sha256:c54438ba7af5c051f986abcbd084d07111a0c442343f3c27941806a4dddcb57c AS frontend-builder
ARG NPM_REGISTRY
ARG VITE_SENTRY_DSN
ARG VITE_APP_RELEASE

WORKDIR /workspace/frontend
ENV COREPACK_ENABLE_STRICT=0 \
    NPM_CONFIG_REGISTRY=${NPM_REGISTRY} \
    VITE_SENTRY_DSN=${VITE_SENTRY_DSN} \
    VITE_APP_RELEASE=${VITE_APP_RELEASE}

RUN npm install -g pnpm@12.26.0 --registry="${NPM_REGISTRY}"

COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm config set registry "${NPM_REGISTRY}" && pnpm install --frozen-lockfile --ignore-scripts

COPY frontend/ ./
RUN pnpm build

# ---------------------------------------------------------------------------
# Stage 2: 生产 Nginx 运行镜像（严禁包含任何 *.map 源码映射文件）
# ---------------------------------------------------------------------------
FROM nginx:1.28.3-alpine@sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236 AS runtime

# 清除默认配置并配置只读根文件系统友好的模板输出目录与 tmpfs 预建脚本
RUN rm -rf /etc/nginx/conf.d/* /usr/share/nginx/html/* \
    && mkdir -p /etc/nginx/templates /etc/nginx/maintenance /etc/nginx/certs /etc/nginx/runtime /var/lib/zghmvp/files \
    && chown 10001:10001 /var/lib/zghmvp/files \
    && chmod 0755 /var/lib/zghmvp/files \
    && printf '#!/bin/sh\nmkdir -p /tmp/nginx/conf.d /tmp/nginx/client_temp /tmp/nginx/proxy_temp /tmp/nginx/fastcgi_temp /tmp/nginx/uwsgi_temp /tmp/nginx/scgi_temp\n' > /docker-entrypoint.d/05-init-tmp-dirs.sh \
    && chmod +x /docker-entrypoint.d/05-init-tmp-dirs.sh

COPY --from=frontend-builder /workspace/frontend/dist/ /usr/share/nginx/html/
RUN find /usr/share/nginx/html -type f -name '*.map' -delete

COPY deploy/nginx/nginx.conf /etc/nginx/nginx.conf
COPY deploy/nginx/security_headers.conf /etc/nginx/security_headers.conf
COPY deploy/nginx/templates/default.conf.template /etc/nginx/templates/default.conf.template
COPY deploy/nginx/maintenance.html /etc/nginx/maintenance/maintenance.html
COPY deploy/nginx/maintenance.json /etc/nginx/maintenance/maintenance.json

# Nginx 官方 entrypoint envsubst 将模板渲染至 tmpfs /tmp/nginx/conf.d，兼容 read_only: true
ENV NGINX_ENVSUBST_OUTPUT_DIR=/tmp/nginx/conf.d \
    PUBLIC_HOSTNAME=localhost \
    GLITCHTIP_FRONTEND_PROJECT_ID=1

EXPOSE 80 443
