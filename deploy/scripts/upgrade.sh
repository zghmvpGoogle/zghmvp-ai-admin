#!/usr/bin/env bash
# 维护窗口升级编排脚本（ADR 0006 / ADR 0014 §3 / #131）
# 用法：./deploy/scripts/upgrade.sh --release <tag> [--env-file <path>] [--compose-file <path> ...]
# 退出码：
#   0 = 全量升级成功，已持久化 APP_RELEASE 并摘除维护开关；
#   1 = 预检失败或冷备失败（未执行任何数据库 DDL，线上未停服或已安全恢复旧版本）；
#   2 = 平台库迁移失败（保留维护开关且严禁自动切回旧镜像，待运维核对版本后处置）；
#   3 = 平台库已升级、其余健康租户已开放、已持久化 APP_RELEASE 并摘除全局维护开关，仅部分明确失败租户已确认隔离待运维核查 run.json 后决定续跑；
#   4 = 数据库迁移进入/提交后在收尾核验或新容器就绪探针阶段异常（保留维护开关且严禁自动回退旧镜像）。
set -euo pipefail
export PYTHONUTF8=1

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

if [[ "$RELEASE_TAG" =~ [[:space:]\"\'] ]]; then
  echo "错误：目标发布镜像标签包含非法空白或引号字符" >&2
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

read_env_release() {
  if [[ -f "$ENV_FILE" ]]; then
    local val
    val="$(grep -E '^APP_RELEASE=' "$ENV_FILE" | tail -n 1 | cut -d'=' -f2- || true)"
    val="${val%\"}"
    val="${val#\"}"
    val="${val%\'}"
    val="${val#\'}"
    if [[ -n "$val" && "$val" != "CHANGE_ME" ]]; then
      printf '%s' "$val"
      return 0
    fi
  fi
  printf '%s' ""
}

detect_running_web_release() {
  local cid image_ref last_part
  cid="$(dc "$RELEASE_TAG" ps -q web 2>/dev/null | head -n 1 || true)"
  if [[ -z "$cid" ]]; then
    printf '%s' ""
    return 0
  fi
  image_ref="$(docker inspect --format '{{.Config.Image}}' "$cid" 2>/dev/null || true)"
  image_ref="${image_ref%%@*}"
  if [[ "$image_ref" == *:* ]]; then
    last_part="${image_ref##*:}"
    if [[ -n "$last_part" && "$last_part" != *"/"* ]]; then
      printf '%s' "$last_part"
      return 0
    fi
  fi
  printf '%s' ""
}

resolve_previous_release() {
  local env_tag running_tag fallback_tag
  env_tag="$(read_env_release)"
  running_tag="$(detect_running_web_release)"
  fallback_tag="${PREVIOUS_APP_RELEASE:-}"

  if [[ -n "$running_tag" ]]; then
    if [[ -n "$env_tag" && "$env_tag" != "$running_tag" ]]; then
      echo "[维护窗口] 警告：${ENV_FILE} 中 APP_RELEASE=${env_tag} 与当前实际运行容器标签 ${running_tag} 不一致，回退基线以实际运行标签 ${running_tag} 为准。" >&2
    fi
    printf '%s' "$running_tag"
    return 0
  fi

  if [[ -n "$env_tag" ]]; then
    printf '%s' "$env_tag"
    return 0
  fi

  if [[ -n "$fallback_tag" && "$fallback_tag" != "CHANGE_ME" ]]; then
    printf '%s' "$fallback_tag"
    return 0
  fi

  echo "错误：无法从运行容器、${ENV_FILE}（APP_RELEASE）或 PREVIOUS_APP_RELEASE 确定当前线上旧版本标签，拒绝在无可靠回退基线时执行升级。" >&2
  return 1
}

persist_app_release() {
  local new_tag="$1"
  local env_dir tmp_file
  env_dir="$(dirname "$ENV_FILE")"
  mkdir -p "$env_dir"
  tmp_file="${ENV_FILE}.tmp.$$"
  trap 'rm -f "$tmp_file"' RETURN

  if [[ -f "$ENV_FILE" ]]; then
    cp -p "$ENV_FILE" "$tmp_file"
    awk -v tag="$new_tag" '
      BEGIN { updated = 0 }
      /^APP_RELEASE=/ {
        if (!updated) {
          print "APP_RELEASE=" tag
          updated = 1
        }
        next
      }
      { print }
      END {
        if (!updated) {
          print "APP_RELEASE=" tag
        }
      }
    ' "$ENV_FILE" > "$tmp_file"
  else
    umask 077
    printf 'APP_RELEASE=%s\n' "$new_tag" > "$tmp_file"
  fi
  mv -f "$tmp_file" "$ENV_FILE"
  trap - RETURN
}

PREVIOUS_TAG="$(resolve_previous_release)"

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
printf '%s\n' "release=${RELEASE_TAG} previous=${PREVIOUS_TAG} started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$MAINTENANCE_FLAG"

# 3. 优雅停止 web 与 worker（最长等待 60 秒）
echo "[步骤 3/5] 停止 web 与 worker（优雅等待 60 秒）..."
dc "$PREVIOUS_TAG" stop -t 60 web worker

# 4. 在 ops 容器内执行冷备 -> 平台库单事务迁移 -> 逐库租户迁移 -> 校验
echo "[步骤 4/5] 执行 maintenance upgrade（冷备、平台库与租户库迁移）..."
set +e
dc "$RELEASE_TAG" run --rm ops maintenance upgrade --release "$RELEASE_TAG"
UPGRADE_RC=$?
set -e

# 5. 按严格退出码状态机处置：
#    - 0 / 3：平台库迁移已完成（3 表示存在明确失败且已确认隔离的租户），拉起新版本并校验就绪后原子持久化 APP_RELEASE，最后摘除维护开关；
#    - 1：仅预检/冷备阶段失败（未执行任何 DDL），允许安全恢复 PREVIOUS_TAG 并摘除维护开关；
#    - 2 / 4 / 其他：已进入数据库 DDL 阶段、存在终态不明/占锁租户或迁移后异常，必须保留维护开关并严禁自动拉起旧版镜像接管流量！
if [[ $UPGRADE_RC -eq 0 || $UPGRADE_RC -eq 3 ]]; then
  echo "[步骤 5/5] 启动新版本服务（tag=${RELEASE_TAG}）..."
  dc "$RELEASE_TAG" up -d web worker nginx
  # web 重启后容器内网 IP 可能变化，重载 Nginx 以立即刷新 upstream DNS 解析
  dc "$RELEASE_TAG" exec -T nginx nginx -s reload >/dev/null 2>&1 || true
  if ! wait_for_ready; then
    echo "[维护窗口] 新版本就绪探针失败（数据库迁移已提交），已保留维护开关且拒绝回退旧镜像，请立即人工排查。" >&2
    exit 4
  fi
  persist_app_release "$RELEASE_TAG"
  rm -f "$MAINTENANCE_FLAG"
  ELAPSED=$(( $(date +%s) - START_TS ))
  if [[ $UPGRADE_RC -eq 3 ]]; then
    echo "[维护窗口] 升级完成并已写入 APP_RELEASE=${RELEASE_TAG}（耗时 ${ELAPSED} 秒），其余健康租户已开放，部分失败租户已确认隔离，请查看 run.json 中的 tenant_issues 后再决定续跑。" >&2
  else
    echo "[维护窗口] 升级全部完成并已写入 APP_RELEASE=${RELEASE_TAG}（耗时 ${ELAPSED} 秒），服务已恢复对外开放。"
  fi
  exit "$UPGRADE_RC"
elif [[ $UPGRADE_RC -eq 1 ]]; then
  echo "[步骤 5/5] 冷备或前置阶段失败（退出码 1，未触碰任何数据库 DDL），自动恢复旧版本（tag=${PREVIOUS_TAG}）..." >&2
  dc "$PREVIOUS_TAG" up -d web worker nginx
  dc "$PREVIOUS_TAG" exec -T nginx nginx -s reload >/dev/null 2>&1 || true
  if ! wait_for_ready; then
    echo "[维护窗口] 旧版本恢复后就绪探针未通过，已保留维护开关以便运维排查。" >&2
    exit 1
  fi
  rm -f "$MAINTENANCE_FLAG"
  ELAPSED=$(( $(date +%s) - START_TS ))
  echo "[维护窗口] 本次发布已取消，已安全恢复旧版本（tag=${PREVIOUS_TAG}，耗时 ${ELAPSED} 秒）。" >&2
  exit 1
else
  ELAPSED=$(( $(date +%s) - START_TS ))
  echo "[步骤 5/5] 严重告警：迁移阶段或迁移后核验异常（退出码 ${UPGRADE_RC}，耗时 ${ELAPSED} 秒）。" >&2
  echo "[维护窗口] 为防止旧版代码接入已变更数据库结构，已保留维护开关 ${MAINTENANCE_FLAG} 且未自动启动旧版本容器；请核查 BACKUP_ROOT/maintenance/<run_id>/run.json 与 alembic_version 后人工处置。" >&2
  exit "$UPGRADE_RC"
fi
