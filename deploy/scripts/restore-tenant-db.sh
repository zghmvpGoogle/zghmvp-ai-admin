#!/usr/bin/env bash
# 租户库 plain pg_dump 冷备自动化恢复与 COMMENT ON DATABASE 核验封装（BL-050 / Q8）
# 用法：PG_ADMIN_URL="postgresql+psycopg://..." ./deploy/scripts/restore-tenant-db.sh \
#         --tenant-id <UUID> --target-db <db_name> --dump-file <sql_path>
set -euo pipefail
export PYTHONUTF8=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

if [[ -z "${PG_ADMIN_URL:-}" && -z "${TEST_POSTGRES_ADMIN_URL:-}" ]]; then
  echo "错误：请先通过环境变量 PG_ADMIN_URL 设置管理库连接串（禁止在命令行参数传递口令）。" >&2
  exit 2
fi

cd "${REPO_ROOT}/backend"
if command -v uv >/dev/null 2>&1; then
  exec uv run python -m scripts.restore_tenant_db "$@"
else
  exec python3 -m scripts.restore_tenant_db "$@"
fi
