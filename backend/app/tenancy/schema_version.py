"""平台库与租户库 Alembic 迁移树 head 读取及平台库启动版本核对（ADR 0006）。"""

import logging
from configparser import ConfigParser
from functools import lru_cache
from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

PLATFORM_ALEMBIC_SECTION: Literal["platform"] = "platform"
TENANT_ALEMBIC_SECTION: Literal["tenant"] = "tenant"
DEFAULT_ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


class PlatformSchemaVersionError(RuntimeError):
    """平台库当前迁移版本与代码迁移树 head 不一致时抛出的启动失败错误。"""


def load_alembic_config(
    ini_path: Path | str | None = None,
    *,
    ini_section: str = "alembic",
) -> Config:
    """以显式 UTF-8 编码加载 Alembic 配置文件，避免 LC_ALL=C 下 Alembic encoding='locale' 触发 ASCII 解码异常。"""
    resolved_path = DEFAULT_ALEMBIC_INI if ini_path is None else Path(ini_path)
    if not resolved_path.is_file():
        raise RuntimeError(f"未找到 Alembic 配置文件：{resolved_path}")
    cfg = Config(str(resolved_path), ini_section=ini_section)
    cfg.config_args["here"] = resolved_path.absolute().parent.as_posix()
    file_config = ConfigParser(cfg.config_args)
    file_config.read([resolved_path], encoding="utf-8")
    cfg.file_config = file_config
    return cfg


@lru_cache(maxsize=8)
def _load_single_head_cached(section: Literal["platform", "tenant"], ini_path_str: str) -> str:
    cfg = load_alembic_config(ini_path_str, ini_section=section)
    heads = ScriptDirectory.from_config(cfg).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"迁移树 {section} 必须有且仅有一个 head，当前为：{', '.join(heads) or '无'}")
    return heads[0]


def get_migration_head(
    section: Literal["platform", "tenant"],
    *,
    alembic_ini: Path | None = None,
) -> str:
    """读取指定迁移树的唯一 head 版本号。"""
    ini_path = DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini
    if not ini_path.is_file():
        raise RuntimeError(f"未找到 Alembic 配置文件：{ini_path}")
    if alembic_ini is None:
        return _load_single_head_cached(section, str(ini_path.resolve()))
    cfg = load_alembic_config(ini_path, ini_section=section)
    heads = ScriptDirectory.from_config(cfg).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"迁移树 {section} 必须有且仅有一个 head，当前为：{', '.join(heads) or '无'}")
    return heads[0]


def get_platform_schema_head(*, alembic_ini: Path | None = None) -> str:
    """读取平台库迁移树（migrations/platform）的唯一 head。"""
    return get_migration_head(PLATFORM_ALEMBIC_SECTION, alembic_ini=alembic_ini)


def get_tenant_schema_head(*, alembic_ini: Path | None = None) -> str:
    """读取租户库迁移树（migrations/tenant）的唯一 head。"""
    return get_migration_head(TENANT_ALEMBIC_SECTION, alembic_ini=alembic_ini)


async def verify_platform_schema_head(platform_engine: AsyncEngine) -> str:
    """启动核对：平台库当前 alembic_version 必须严格等于代码平台迁移树 head，否则打印中文原因并拒绝启动。

    供 Web 服务 lifespan 与 worker 启动入口共同调用；固定使用仓内默认迁移树，日志绝不输出连接串或口令。
    """
    target_head = get_platform_schema_head()

    async with platform_engine.connect() as conn:
        version_table = (await conn.execute(text("SELECT to_regclass('alembic_version')"))).scalar_one_or_none()
        if version_table is None:
            message = (
                f"平台库迁移版本校验失败：未找到 alembic_version 表，代码要求版本为 {target_head}，"
                "拒绝启动，请先执行平台库迁移"
            )
            logger.error(message, extra={"expected_head": target_head, "current_revision": None})
            raise PlatformSchemaVersionError(message)

        revisions = [str(row[0]) for row in (await conn.execute(text("SELECT version_num FROM alembic_version"))).all()]

    if len(revisions) == 0:
        message = (
            f"平台库迁移版本校验失败：alembic_version 表为空，代码要求版本为 {target_head}，"
            "拒绝启动，请先执行平台库迁移"
        )
        logger.error(message, extra={"expected_head": target_head, "current_revision": None})
        raise PlatformSchemaVersionError(message)

    if len(revisions) > 1:
        joined = ", ".join(revisions)
        message = f"平台库迁移版本校验失败：检测到多个版本号（{joined}），代码要求唯一版本 {target_head}，拒绝启动"
        logger.error(message, extra={"expected_head": target_head, "current_revisions": revisions})
        raise PlatformSchemaVersionError(message)

    current_revision = revisions[0]
    if current_revision != target_head:
        message = (
            f"平台库迁移版本与代码不符：当前版本为 {current_revision}，代码要求版本为 {target_head}，"
            "拒绝启动，请先执行平台库迁移"
        )
        logger.error(message, extra={"expected_head": target_head, "current_revision": current_revision})
        raise PlatformSchemaVersionError(message)

    return current_revision
