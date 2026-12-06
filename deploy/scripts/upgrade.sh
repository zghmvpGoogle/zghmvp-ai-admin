#!/usr/bin/env bash
# 维护窗口升级编排脚本（ADR 0006 / ADR 0014 §3 / S7A-P2 / #131）
# 用法：./deploy/scripts/upgrade.sh --release <tag> [--compose-file <path> ...]
# 退出码：0=全量升级成功；1=预检失败或冷备失败（未停服或已恢复旧版本）；
#         2=平台库迁移失败已自动回滚并恢复旧版本；3=平台库已升级、部分租户维护中待续跑。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
MAINTENANCE_FLAG="${DEPLOY_DIR}/runtime/maintenance.on"

RELEASE_TAG=""
READY_URL="${UPGRADE_READY_URL:-https://127.0.0.1/api/v1/health/ready}"
READY_TIMEOUT_SECONDS="${UPGRADE_READY_TIMEOUT_SECONDS:-120}"
COMPOSE_FILES=("${DEPLOY_DIR}/compose.yaml")
ENV_FILE="${DEPLOY_ENV_FILE:-${DEPLOY_DIR}/.env.production}"

usage() {
  cat >&2 <<'EOF'
用法：upgrade.sh --release <目标镜像标签> [--env-file <路径>] [--compose-file <路径>] [--ready-url <URL>]
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --release)
      [[ $# -ge 2 ]] || { echo "错误：--release 缺少标签值" >&2; exit 1; }
      RELEASE_TAG="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || { echo "错误：--env-file 缺少路径" >&2; exit 1; }
      ENV_FILE="$2"
      shift 2
      ;;
    --compose-file)
      [[ $# -ge 2 ]] || { echo "错误：--compose-file 缺少路径" >&2; exit 1; }
      COMPOSE_FILES+=("$2")
      shift 2
      ;;
    --ready-url)
      [[ $# -ge 2 ]] || { echo "错误：--ready-url 缺少地址" >&2; exit 1; }
      READY_URL="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "错误：不支持的参数：$1" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$RELEASE_TAG" ]]; then
  echo "错误：必须通过 --release 指定目标发布镜像标签" >&2
  usage
  exit 1
fi

START_TS="$(date +%s)"

dc() {
  local tag="$1"
  shift
  local args=()
  if [[ -f "$ENV_FILE" ]]; then
    args+=(--env-file "$ENV_FILE")
  fi
  local f
  for f in "${COMPOSE_FILES[@]}"; do
    args+=(-f "$f")
  done
  APP_RELEASE="$tag" docker compose "${args[@]}" "$@"
}

read_previous_release() {
  if [[ -f "$ENV_FILE" ]]; then
    local val
    val="$(grep -E '^APP_RELEASE=' "$ENV_FILE" | tail -n 1 | cut -d'=' -f2- || true)"
    val="${val%\"}"
    val="${val#\"}"
    if [[ -n "$val" && "$val" != "CHANGE_ME" ]]; then
      printf '%s' "$val"
      return 0
    fi
  fi
  printf '%s' "${PREVIOUS_APP_RELEASE:-$RELEASE_TAG}"
}

PREVIOUS_TAG="$(read_previous_release)"

wait_for_ready() {
  local deadline=$(( $(date +%s) + READY_TIMEOUT_SECONDS ))
  echo "[维护窗口] 等待就绪探针返回 200：${READY_URL}"
  while [[ $(date +%s) -le $deadline ]]; do
    if curl -kfsS --max-time 5 "$READY_URL" >/dev/null 2>&1; then
      echo "[维护窗口] 就绪探针已通过（HTTP 200）。"
      return 0
    fi
    sleep 2
  done
  echo "[维护窗口] 错误：等待就绪探针超时（>${READY_TIMEOUT_SECONDS} 秒）。" >&2
  return 1
}

echo "[维护窗口] 开始升级演练/发布：旧版本=${PREVIOUS_TAG} -> 新版本=${RELEASE_TAG}"

# 1. 只读预检（服务保持在线；不满足直接退出码 1 且绝不停服）
echo "[步骤 1/5] 执行只读预检（maintenance preflight）..."
if ! dc "$RELEASE_TAG" run --rm ops maintenance preflight --release "$RELEASE_TAG"; then
  echo "[维护窗口] 预检未通过，已中止发布，线上服务未受任何影响。" >&2
  exit 1
fi

# 2. 开启 Nginx 全局维护开关
echo "[步骤 2/5] 创建维护开关 ${MAINTENANCE_FLAG}（接口立即返回 503 SYSTEM_MAINTENANCE）..."
mkdir -p "$(dirname "$MAINTENANCE_FLAG")"
printf '%s\n' "release=${RELEASE_TAG} started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$MAINTENANCE_FLAG"

# 3. 优雅停止 web 与 worker（最长等待 60 秒）
echo "[步骤 3/5] 停止 web 与 worker（优雅等待 60 秒）..."
dc "$PREVIOUS_TAG" stop -t 60 web worker

# 4. 在 ops 容器内执行冷备 -> 平台库单事务迁移 -> 逐库租户迁移 -> 校验
echo "[步骤 4/5] 执行 maintenance upgrade（冷备、平台库与租户库迁移）..."
set +e
dc "$RELEASE_TAG" run --rm ops maintenance upgrade --release "$RELEASE_TAG"
UPGRADE_RC=$?
set -e

# 5. 按退出码决定启动新标签或回退旧标签，等待 /health/ready 200 后摘除维护开关
if [[ $UPGRADE_RC -eq 0 || $UPGRADE_RC -eq 3 ]]; then
  echo "[步骤 5/5] 启动新版本服务（tag=${RELEASE_TAG}）..."
  dc "$RELEASE_TAG" up -d web worker nginx
  # web 重启后容器内网 IP 可能变化，重载 Nginx 以立即刷新 upstream DNS 解析
  dc "$RELEASE_TAG" exec -T nginx nginx -s reload >/dev/null 2>&1 || true
  if ! wait_for_ready; then
    echo "[维护窗口] 新版本就绪探针失败，保留维护开关以便运维排查。" >&2
    exit 1
  fi
  rm -f "$MAINTENANCE_FLAG"
  ELAPSED=$(( $(date +%s) - START_TS ))
  if [[ $UPGRADE_RC -eq 3 ]]; then
    echo "[维护窗口] 升级完成（耗时 ${ELAPSED} 秒），部分租户处于维护中，请排查后执行 tenants migrate --tenant <编码> 续跑。" >&2
  else
    echo "[维护窗口] 升级全部完成（耗时 ${ELAPSED} 秒），服务已恢复对外开放。"
  fi
  exit "$UPGRADE_RC"
else
  echo "[步骤 5/5] 升级失败（退出码 ${UPGRADE_RC}），自动恢复旧版本（tag=${PREVIOUS_TAG}）..." >&2
  dc "$PREVIOUS_TAG" up -d web worker nginx
  dc "$PREVIOUS_TAG" exec -T nginx nginx -s reload >/dev/null 2>&1 || true
  if ! wait_for_ready; then
    echo "[维护窗口] 旧版本恢复后就绪探针仍未通过，保留维护开关以便运维排查。" >&2
    exit "$UPGRADE_RC"
  fi
  rm -f "$MAINTENANCE_FLAG"
  ELAPSED=$(( $(date +%s) - START_TS ))
  echo "[维护窗口] 本次发布已取消，已恢复旧版本（tag=${PREVIOUS_TAG}，耗时 ${ELAPSED} 秒）。" >&2
  exit "$UPGRADE_RC"
fi
