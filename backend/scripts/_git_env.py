"""Git 子进程环境清洗与隔离工具。

消除从 `.husky/pre-commit` 或嵌套 worktree 钩子继承的仓库局部环境变量（如 `GIT_DIR`、`GIT_INDEX_FILE`），
确保 `git rev-parse` 与测试临时仓库的目录发现严格由 `cwd` 决定，绝不污染外层主仓库 `.git/config`。

不注册为 AI 工具：本模块仅用于开发与测试基础设施的 Git 子进程环境隔离，不包含任何业务查询或操作能力。
"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

REPO_LOCAL_GIT_ENV_VARS: Final[frozenset[str]] = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CEILING_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CONFIG",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_INTERNAL_SUPER_PREFIX",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
_REPO_LOCAL_GIT_ENV_PREFIXES: Final[tuple[str, ...]] = (
    "GIT_CONFIG_KEY_",
    "GIT_CONFIG_VALUE_",
)


def sanitized_git_env(
    base_env: Mapping[str, str] | None = None,
    *,
    isolate_all_git_vars: bool = False,
    ceiling_dir: Path | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构造隔离后的 Git 子进程环境变量字典。"""
    source = os.environ if base_env is None else base_env
    if isolate_all_git_vars:
        cleaned = {k: v for k, v in source.items() if not k.startswith("GIT_")}
        cleaned["GIT_CONFIG_NOSYSTEM"] = "1"
        cleaned["GIT_CONFIG_GLOBAL"] = "/dev/null"
    else:
        cleaned = {
            k: v
            for k, v in source.items()
            if k not in REPO_LOCAL_GIT_ENV_VARS and not k.startswith(_REPO_LOCAL_GIT_ENV_PREFIXES)
        }
    cleaned["GIT_TERMINAL_PROMPT"] = "0"
    if ceiling_dir is not None:
        cleaned["GIT_CEILING_DIRECTORIES"] = str(ceiling_dir)
    if extra is not None:
        cleaned.update(extra)
    return cleaned
