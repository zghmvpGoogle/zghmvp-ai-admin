#!/usr/bin/env bash
# 为 CI 与本地生产形态演练生成一次性随机密钥、自签 TLS 证书与 deploy/.env.production（严禁提交到 Git）。
set -euo pipefail
export PYTHONUTF8=1

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
SECRETS_DIR="${DEPLOY_DIR}/secrets"
ENV_FILE="${DEPLOY_DIR}/.env.production"

PUBLIC_HOSTNAME="${PUBLIC_HOSTNAME:-localhost}"
APP_RELEASE="${APP_RELEASE:-ci-test}"
CI_HTTP_PORT="${CI_HTTP_PORT:-18080}"
CI_HTTPS_PORT="${CI_HTTPS_PORT:-18443}"
VITE_SENTRY_DSN="${VITE_SENTRY_DSN:-}"
GLITCHTIP_FRONTEND_PROJECT_ID="${GLITCHTIP_FRONTEND_PROJECT_ID:-1}"

mkdir -p "${SECRETS_DIR}" "${DEPLOY_DIR}/runtime"
rm -f "${DEPLOY_DIR}/runtime/maintenance.on"

gen_hex() {
  local bytes="$1"
  openssl rand -hex "${bytes}"
}

gen_fernet_key() {
  # 32 字节 URL-safe base64（与 cryptography.fernet.Fernet.generate_key 一致）
  openssl rand 32 | openssl base64 -A | tr '+/' '-_'
}

PG_SUPER_PW="$(gen_hex 24)"
MIGRATOR_PW="$(gen_hex 24)"
APP_PW="$(gen_hex 24)"
GLITCHTIP_DB_PW="$(gen_hex 24)"
TOKEN_SIGNING_KEY="$(gen_hex 32)"
CONFIG_ENC_KEY="$(gen_fernet_key)"
GLITCHTIP_SECRET_KEY="$(gen_hex 32)"

write_secret() {
  local name="$1"
  local value="$2"
  printf '%s' "${value}" > "${SECRETS_DIR}/${name}"
  # CI 临时容器以非 root UID（999/10001/101）只读挂载，确保宿主机 bind-mount 可读
  chmod 0644 "${SECRETS_DIR}/${name}"
}

write_secret "postgres_superuser_password" "${PG_SUPER_PW}"
write_secret "zghmvp_migrator_password" "${MIGRATOR_PW}"
write_secret "zghmvp_app_password" "${APP_PW}"
write_secret "glitchtip_db_password" "${GLITCHTIP_DB_PW}"
write_secret "platform_database_url" "postgresql+psycopg://zghmvp_app:${APP_PW}@postgres:5432/zghmvp_platform"
write_secret "migration_database_url" "postgresql+psycopg://zghmvp_migrator:${MIGRATOR_PW}@postgres:5432/zghmvp_platform"
write_secret "token_signing_key" "${TOKEN_SIGNING_KEY}"
write_secret "config_encryption_key" "${CONFIG_ENC_KEY}"
write_secret "glitchtip_secret_key" "${GLITCHTIP_SECRET_KEY}"
write_secret "glitchtip_database_url" "postgres://glitchtip:${GLITCHTIP_DB_PW}@postgres:5432/glitchtip"

# 自签 TLS 证书（CN=localhost，SAN=DNS:localhost,IP:127.0.0.1）
openssl req -x509 -nodes -newkey rsa:2048 -days 7 \
  -keyout "${SECRETS_DIR}/tls.key" \
  -out "${SECRETS_DIR}/tls.crt" \
  -subj "/CN=${PUBLIC_HOSTNAME}" \
  -addext "subjectAltName=DNS:${PUBLIC_HOSTNAME},DNS:localhost,IP:127.0.0.1" \
  >/dev/null 2>&1
chmod 0644 "${SECRETS_DIR}/tls.crt" "${SECRETS_DIR}/tls.key"

cat > "${ENV_FILE}" <<EOF
APP_RELEASE=${APP_RELEASE}
PUBLIC_HOSTNAME=${PUBLIC_HOSTNAME}
POSTGRES_APP_DB=zghmvp_platform
CI_HTTP_PORT=${CI_HTTP_PORT}
CI_HTTPS_PORT=${CI_HTTPS_PORT}
VITE_SENTRY_DSN=${VITE_SENTRY_DSN}
GLITCHTIP_FRONTEND_PROJECT_ID=${GLITCHTIP_FRONTEND_PROJECT_ID}
EOF
chmod 0644 "${ENV_FILE}"

echo "[ci-prepare-secrets] 已在 ${SECRETS_DIR} 与 ${ENV_FILE} 生成一次性演练密钥与自签证书（严禁入库）。"
