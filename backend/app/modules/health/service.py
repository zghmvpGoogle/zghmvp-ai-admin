"""健康检查与容器就绪探针。

不注册为 AI 工具：仅供负载均衡、容器编排与运维探活，不涉及业务数据。
"""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.modules.health.schemas import HealthRead
from app.tenancy.schema_version import verify_platform_schema_head

logger = logging.getLogger(__name__)


def get_health() -> HealthRead:
    return HealthRead(status="ok")


async def check_readiness(platform_engine: AsyncEngine) -> bool:
    """就绪判定：平台库可执行 SELECT 1 且迁移版本等于平台迁移树 head；失败仅记安全摘要，不向外泄露细节。"""
    try:
        async with platform_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await verify_platform_schema_head(platform_engine)
        return True
    except Exception as exc:
        logger.warning(
            "就绪探针检查未通过",
            extra={"exception_type": type(exc).__qualname__},
        )
        return False
