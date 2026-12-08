# syntax=docker/dockerfile:1.10
# 后端多阶段生产镜像：非 root 运行、内置 PostgreSQL 18 客户端工具、web / worker / ops 共享（S7A-P1 / #130）

ARG APT_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian
ARG APT_SECURITY_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian-security
ARG PGDG_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/postgresql/repos/apt
ARG PYPI_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv-bin
FROM postgres:18.6-bookworm@sha256:f1ea2a1a4fb7b68d4836be1fdcb8a6466a89b072158bf9d97663600538c294c5 AS pg18-bin

# ---------------------------------------------------------------------------
# Stage 1: 构建期依赖安装（uv sync --locked --no-dev）
# ---------------------------------------------------------------------------
FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS builder
ARG PYPI_INDEX_URL

COPY --from=uv-bin /uv /uvx /usr/local/bin/

WORKDIR /app
ENV LANG=C.UTF-8 \
    PYTHONUTF8=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_DEFAULT_INDEX=${PYPI_INDEX_URL}

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY alembic.ini ./
COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts
RUN uv sync --locked --no-dev --no-editable

# ---------------------------------------------------------------------------
# Stage 2: 生产运行时（非 root 用户 zghmvp + PostgreSQL 18 客户端工具）
# ---------------------------------------------------------------------------
FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS runtime
ARG APT_MIRROR
ARG APT_SECURITY_MIRROR
ARG PGDG_MIRROR

RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i "s|http://deb.debian.org/debian-security|${APT_SECURITY_MIRROR}|g; s|http://deb.debian.org/debian|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gnupg; \
    install -d -m 0755 /usr/share/postgresql-common/pgdg; \
    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc | gpg --dearmor -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg; \
    echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.gpg] ${PGDG_MIRROR} bookworm-pgdg main" > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends postgresql-client-18; \
    apt-get purge -y --auto-remove gnupg; \
    rm -rf /var/lib/apt/lists/*

# 共享组 gid=999（与官方 postgres 镜像 postgres 组一致），实现备份卷 2770 最小权限共享
RUN set -eux; \
    groupadd --gid 999 pgbackup || true; \
    groupadd --gid 10001 zghmvp; \
    useradd --uid 10001 --gid 10001 --groups 999 --create-home --home-dir /home/zghmvp --shell /usr/sbin/nologin zghmvp; \
    mkdir -p /app /var/lib/zghmvp/files /var/lib/zghmvp/backups/base /var/lib/zghmvp/backups/wal /var/lib/zghmvp/backups/dumps /var/lib/zghmvp/backups/maintenance /var/lib/zghmvp/backups/restore; \
    chown -R 10001:10001 /app /var/lib/zghmvp/files; \
    chmod 0755 /var/lib/zghmvp /var/lib/zghmvp/files; \
    chown -R 10001:999 /var/lib/zghmvp/backups; \
    chmod -R 2770 /var/lib/zghmvp/backups

COPY --from=uv-bin /uv /usr/local/bin/uv
# pg_archivecleanup 位于 Debian postgresql-18 服务端包（仅依赖 libc，67 KB），从已锁定的同版本 PG 18 镜像单文件拷入
COPY --from=pg18-bin /usr/lib/postgresql/18/bin/pg_archivecleanup /usr/lib/postgresql/18/bin/pg_archivecleanup
COPY --from=builder --chown=10001:10001 /app /app

WORKDIR /app
ENV PATH="/app/.venv/bin:/usr/lib/postgresql/18/bin:${PATH}" \
    LANG=C.UTF-8 \
    PYTHONUTF8=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_SYNC=1 \
    UV_OFFLINE=1 \
    UV_CACHE_DIR=/tmp/uv-cache \
    HOME=/tmp

RUN set -eux; \
    pg_dump --version; \
    pg_restore --version; \
    pg_basebackup --version; \
    pg_verifybackup --version; \
    pg_archivecleanup --version

USER zghmvp
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4", "--proxy-headers", "--forwarded-allow-ips=172.30.0.0/24"]
