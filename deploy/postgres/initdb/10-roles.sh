#!/usr/bin/env bash
# PostgreSQL 18 首次初始化脚本：从 Docker secrets 读取口令，建立三账号隔离模型与平台库、GlitchTip 独立库。
# 严禁回显或记录任何口令原文；遇到缺失文件或 CHANGE_ME 占位值立即失败退出。
set -euo pipefail

read_secret_file() {
  local secret_path="$1"
  local label="$2"
  if [[ ! -r "$secret_path" ]]; then
    echo "初始化失败：无法读取密钥文件 ${label} (${secret_path})" >&2
    exit 1
  fi
  local value
  value="$(tr -d '\r\n' < "$secret_path")"
  if [[ -z "$value" || "$value" == *"CHANGE_ME"* ]]; then
    echo "初始化失败：密钥文件 ${label} 为空或仍为 CHANGE_ME 占位值" >&2
    exit 1
  fi
  printf '%s' "$value"
}

MIGRATOR_PASSWORD="$(read_secret_file /run/secrets/zghmvp_migrator_password zghmvp_migrator_password)"
APP_PASSWORD="$(read_secret_file /run/secrets/zghmvp_app_password zghmvp_app_password)"
GLITCHTIP_PASSWORD="$(read_secret_file /run/secrets/glitchtip_db_password glitchtip_db_password)"
APP_DB_NAME="${POSTGRES_APP_DB:-zghmvp_platform}"

# 仅通过 psql 变量绑定传入口令，绝不开启 -e/-a 或回显 SQL
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v migrator_pw="$MIGRATOR_PASSWORD" \
  -v app_pw="$APP_PASSWORD" \
  -v glitchtip_pw="$GLITCHTIP_PASSWORD" \
  -v app_db="$APP_DB_NAME" <<'EOSQL'
SET password_encryption = 'scram-sha-256';

-- 1. 组角色：低权限运行组与审计只追加属主组（与 S5A 迁移保持同口径）
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_app_runtime') THEN
        CREATE ROLE zghmvp_app_runtime NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_audit_owner') THEN
        CREATE ROLE zghmvp_audit_owner NOLOGIN;
    END IF;
END
$$;

-- 2. 迁移账号：拥有建库、建角色、复制权限（pg_basebackup）与审计属主成员资格，非超级用户
SELECT format(
    'CREATE ROLE zghmvp_migrator LOGIN NOSUPERUSER CREATEDB CREATEROLE REPLICATION PASSWORD %L',
    :'migrator_pw'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_migrator') \gexec

GRANT zghmvp_audit_owner TO zghmvp_migrator WITH ADMIN OPTION;
GRANT zghmvp_app_runtime TO zghmvp_migrator WITH ADMIN OPTION;
-- 允许迁移账号在单租户恢复改名交换与平台库回滚时终止非超级用户连接（如 zghmvp_app 连接池）
GRANT pg_signal_backend TO zghmvp_migrator;

-- 3. 运行账号：无 DDL / 建库 / 建角色权限，仅为 zghmvp_app_runtime 成员
SELECT format(
    'CREATE ROLE zghmvp_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L',
    :'app_pw'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_app') \gexec

GRANT zghmvp_app_runtime TO zghmvp_app;

-- 4. GlitchTip 独立账号与数据库（与业务库彻底隔离）
SELECT format(
    'CREATE ROLE glitchtip LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD %L',
    :'glitchtip_pw'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'glitchtip') \gexec

SELECT format('CREATE DATABASE %I OWNER zghmvp_migrator ENCODING ''UTF8''', :'app_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_db') \gexec

SELECT 'CREATE DATABASE glitchtip OWNER glitchtip ENCODING ''UTF8'''
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'glitchtip') \gexec

-- 收紧默认 PUBLIC 建表权限，防止运行账号在平台库 public 模式建表
\connect :"app_db"
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO zghmvp_migrator;
GRANT USAGE ON SCHEMA public TO zghmvp_app_runtime;
EOSQL

echo "PostgreSQL 18 双账号与独立监控库初始化完成（平台库：${APP_DB_NAME}）。"
