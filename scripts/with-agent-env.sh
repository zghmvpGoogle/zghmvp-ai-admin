#!/usr/bin/env bash
# 从仓库根目录的 .env.local 读取 AI 工具需要的变量，注入环境后启动 MCP 客户端。
# 只读取下面列出的变量，不加载 .env.local 中的其他内容（例如开发用模型密钥）。
# 变量为空或不存在时照常启动，只有依赖它的 MCP 连不上。
#
# 用法：scripts/with-agent-env.sh claude
#       scripts/with-agent-env.sh codex

set -euo pipefail

VARS=(TANSTACK_API_KEY)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT/.env.local"

if [ $# -eq 0 ]; then
  echo "用法：$0 <命令> [参数...]，例如 $0 claude" >&2
  exit 2
fi

if [ -f "$ENV_FILE" ]; then
  for var in "${VARS[@]}"; do
    # 只解析 KEY=VALUE 行，不执行文件内容；去掉值两侧的引号
    line="$(grep -E "^[[:space:]]*${var}=" "$ENV_FILE" | tail -n 1 || true)"
    [ -n "$line" ] || continue
    value="${line#*=}"
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    if [ -n "$value" ]; then
      export "$var=$value"
    fi
  done
fi

exec "$@"
