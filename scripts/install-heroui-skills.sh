#!/usr/bin/env bash
# 安装 HeroUI 官方技能（heroui-theming、heroui-react）和 DESIGN.md，只使用已审阅、已校验摘要的内容。
#
# HeroUI 官方安装脚本 https://heroui.com/install 的 project 模式做的事是：
# 下载 <BASE_URL>/skills/<技能>.tar.gz，解压到 .claude/skills/<技能> 和 .agents/skills/<技能>。
# 远程 URL 的内容随时可能变化，所以这里不把它交给 bash 执行，而是：
#   1. 下载官方安装脚本，与审阅时的 sha256 比对，不一致就停下（说明官方安装方式变了，需重新审阅）；
#   2. 下载技能压缩包和 DESIGN.md，与入库时的 sha256 比对，不一致就停下；
#   3. 按该脚本 project 模式的做法解压到 .agents/skills/，并在 .claude/skills/ 建相对链接（与 skills CLI 的布局一致）。
# 更新版本时：先人工审阅新内容，再改下面的摘要，并同步 docs/agents/dev-environment.md。
#
# 用法：在仓库根目录执行 scripts/install-heroui-skills.sh [--with-design-md]

set -euo pipefail

BASE_URL="https://heroui.com"  # 官方脚本默认的 docs.heroui.com 在部分网络下无法连接，内容相同

INSTALLER_SHA256="9e438a7ae364044d8104399d729c639ed4861bfd16a439d942f043789bfbab06"
DESIGN_MD_SHA256="29fb406ffad4e5a642a4fc2e6cc01de9ba9fb0df21c1474e85f990770ae8e2b9"
SKILLS=(
  "heroui-theming 258dfc3a34d96bb6d6ac867d22996c7e2d46f5751ea9798e07f683abc45f56c2"
  "heroui-react 853b323ad0f8405a1883313162405e0581b49098bb7ded3f2a15fabc4cd16d58"
)

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

fetch_verified() {
  local url="$1" expected="$2" out="$3" actual
  curl -fsSL "$url" -o "$out"
  actual="$(shasum -a 256 "$out" | awk '{print $1}')"
  if [ "$actual" != "$expected" ]; then
    echo "摘要不一致：$url" >&2
    echo "  期望 $expected" >&2
    echo "  实际 $actual" >&2
    echo "内容已变化，审阅新内容后再更新本脚本中的摘要。" >&2
    exit 1
  fi
  echo "✓ 已校验 $url"
}

fetch_verified "$BASE_URL/install" "$INSTALLER_SHA256" "$TMP/install.sh"

for entry in "${SKILLS[@]}"; do
  read -r name sha <<<"$entry"
  fetch_verified "$BASE_URL/skills/$name.tar.gz" "$sha" "$TMP/$name.tar.gz"
  rm -rf ".agents/skills/$name" ".claude/skills/$name"
  mkdir -p ".agents/skills/$name" .claude/skills
  tar xzf "$TMP/$name.tar.gz" -C ".agents/skills/$name"
  ln -s "../../.agents/skills/$name" ".claude/skills/$name"
  echo "✓ 已安装 $name"
done

# DESIGN.md 会按本项目主题改写，默认不覆盖；加 --with-design-md 才写入 HeroUI 原版
if [ "${1:-}" = "--with-design-md" ]; then
  fetch_verified "$BASE_URL/react/DESIGN.md" "$DESIGN_MD_SHA256" "$TMP/DESIGN.md"
  cp "$TMP/DESIGN.md" frontend/DESIGN.md
  echo "✓ 已写入 frontend/DESIGN.md"
fi
