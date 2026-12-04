#!/usr/bin/env bash
# 从仓库根目录的 .env.local 读取 AI 工具需要的变量，注入环境后启动 MCP 客户端。
# 只读取下面列出的变量，不加载 .env.local 中的其他内容（例如开发用模型密钥）。
# 变量为空或不存在时照常启动，只有依赖它的 MCP 连不上。需要 Node.js（util.parseEnv，项目要求 26.14.0）。
#
# 用法：scripts/with-agent-env.sh claude [参数...]
#       scripts/with-agent-env.sh codex  [参数...]
#       scripts/with-agent-env.sh grok   [参数...]  （支持简写别名 g）
#       scripts/with-agent-env.sh agy    [参数...]

set -euo pipefail

VARS=(TANSTACK_API_KEY)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT/.env.local"

usage() {
  cat <<EOF
用法：$0 <命令> [参数...]

支持四个 AI 客户端（额外参数原样透传）：
  claude   Claude Code（读取 .mcp.json）
  codex    Codex CLI（读取 .codex/config.toml）
  grok     Grok CLI（读取 .grok/config.toml；支持别名 g）
  agy      Antigravity CLI（读取 .agents/mcp_config.json）

示例：
  $0 claude
  $0 codex
  $0 grok
  $0 agy
EOF
}

if [ $# -eq 0 ]; then
  usage >&2
  exit 2
fi

case "$1" in
  -h|--help)
    usage
    exit 0
    ;;
  --)
    shift
    if [ $# -eq 0 ]; then
      usage >&2
      exit 2
    fi
    ;;
esac

CMD="$1"
shift

if [ "$CMD" = "g" ]; then
  CMD="grok"
fi

if ! command -v "$CMD" >/dev/null 2>&1; then
  echo "未找到命令：${CMD}（请确认对应客户端已安装并在 PATH 中）" >&2
  exit 127
fi

if [ -f "$ENV_FILE" ]; then
  if ! command -v node >/dev/null 2>&1; then
    echo "未找到 node，无法解析 ${ENV_FILE}（项目要求 Node.js 26.14.0）" >&2
    exit 127
  fi
  for var in "${VARS[@]}"; do
    # 用 Node 自带的 util.parseEnv 按 dotenv 语法解析（多行引号值、CRLF、行尾注释都按规范处理），
    # 不执行文件内容，只取解析结果中的这一个变量
    value="$(node -e '
      const { readFileSync } = require("node:fs");
      const { parseEnv } = require("node:util");
      const [file, name] = process.argv.slice(1);
      const parsed = parseEnv(readFileSync(file, "utf8"));
      if (Object.hasOwn(parsed, name)) process.stdout.write(parsed[name]);
    ' "$ENV_FILE" "$var")"
    if [ -n "$value" ]; then
      export "$var=$value"
    fi
  done
fi

exec "$CMD" "$@"
