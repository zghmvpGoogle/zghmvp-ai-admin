"""健康检查。

不注册为 AI 工具：仅供负载均衡与运维探活，不涉及业务数据。
"""

from app.modules.health.schemas import HealthRead


def get_health() -> HealthRead:
    return HealthRead(status="ok")
