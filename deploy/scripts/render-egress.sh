#!/usr/bin/env bash
# 出网白名单同源渲染/校验薄包装（调用 backend app.cli ops render-egress）
set -euo pipefail
export PYTHONUTF8=1

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

exec uv run --directory "${REPO_ROOT}/backend" python -m app.cli ops render-egress --repo-root "${REPO_ROOT}" "$@"
