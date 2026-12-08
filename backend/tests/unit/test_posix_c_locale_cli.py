"""严格 POSIX C 区域（LC_ALL=C、PYTHONUTF8=0）下读取含中文注释的 alembic.ini 与运行 CLI 不崩溃。"""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"


def _strict_c_locale_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "PYTHONUTF8"}}
    # 显式关闭 UTF-8 模式，模拟严格 ASCII 环境，验证显式 encoding="utf-8" 读取配置与输出重配置
    return {**env, "LC_ALL": "C", "PYTHONUTF8": "0"}


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=BACKEND_DIR,
        env=_strict_c_locale_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_schema_heads_load_from_chinese_commented_alembic_ini_under_c_locale() -> None:
    probe = _run(
        [
            "-c",
            (
                "from app.tenancy.schema_version import get_platform_schema_head, get_tenant_schema_head; "
                "print(get_platform_schema_head(), get_tenant_schema_head())"
            ),
        ]
    )
    assert probe.returncode == 0, probe.stderr
    assert len(probe.stdout.strip().split()) == 2


def test_cli_prints_chinese_output_under_c_locale() -> None:
    probe = _run(["-m", "app.cli", "ops", "render-egress", "--repo-root", str(REPO_ROOT), "--check"])
    assert probe.returncode == 0, probe.stderr
    assert "出网白名单校验通过" in probe.stdout
