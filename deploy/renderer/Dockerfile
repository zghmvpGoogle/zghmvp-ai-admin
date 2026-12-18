# syntax=docker/dockerfile:1.10
# 独立只读无外网 Chromium 渲染 Sidecar 镜像（BL-030 / ADR 0025）
# 仅安装 Debian Chromium 与开源中文字体 fonts-noto-cjk，以非 root 用户运行，严禁注入业务密钥或挂接数据卷。

ARG APT_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian
ARG APT_SECURITY_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian-security

FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c

ARG APT_MIRROR
ARG APT_SECURITY_MIRROR

RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i "s|http://deb.debian.org/debian-security|${APT_SECURITY_MIRROR}|g; s|http://deb.debian.org/debian|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        chromium \
        fonts-noto-cjk \
        fontconfig; \
    fc-cache -f; \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    groupadd --gid 10001 zghmvp; \
    useradd --uid 10001 --gid 10001 --create-home --home-dir /home/zghmvp --shell /usr/sbin/nologin zghmvp; \
    mkdir -p /app; \
    chown -R 10001:10001 /app

WORKDIR /app
COPY --chown=10001:10001 renderer_server.py /app/renderer_server.py

ENV LANG=C.UTF-8 \
    PYTHONUTF8=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    RENDERER_HOST=0.0.0.0 \
    RENDERER_PORT=8090 \
    RENDERER_CHROMIUM_PATH=/usr/bin/chromium

USER zghmvp
EXPOSE 8090

CMD ["python", "/app/renderer_server.py"]
