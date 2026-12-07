"""平台运维健康检查接口与周期任务参数模型（S7A / #129 / #130 / #131）。"""

from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.tasks.dispatch import TaskPayload

OPS_HEALTH_SWEEP_TASK_NAME: Final[str] = "ops.health_sweep"
OPS_DAILY_BACKUP_TASK_NAME: Final[str] = "ops.daily_backup"

type HealthStatusLiteral = Literal["ok", "warning", "critical"]
type OpsAlertSeverityLiteral = Literal["warning", "critical"]
type OpsMetricScalar = str | int | float | bool | None


class PeriodicOpsPayload(TaskPayload):
    """运维周期任务（ops.health_sweep / ops.daily_backup）v1 载荷模型（兼容 Procrastinate 周期 timestamp）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    payload_version: int = 1
    timestamp: int | None = None


class OpsHealthComponentRead(BaseModel):
    """单个运维健康检查组件状态。"""

    key: str = Field(description="检查项稳定键")
    label: str = Field(description="检查项中文名称")
    status: HealthStatusLiteral = Field(description="检查级别：ok / warning / critical")
    summary: str = Field(description="中文状态摘要（不含口令与敏感数据）")
    metrics: dict[str, OpsMetricScalar] = Field(default_factory=dict, description="不含敏感值的结构化只读指标")


class OpsOpenAlertRead(BaseModel):
    """当前未恢复的平台运维告警条目。"""

    id: UUID = Field(description="告警记录编号")
    alert_key: str = Field(description="告警去重键")
    category: str = Field(description="告警分类")
    severity: OpsAlertSeverityLiteral = Field(description="告警严重级别：warning / critical")
    title: str = Field(description="告警中文标题")
    detail: dict[str, OpsMetricScalar] = Field(default_factory=dict, description="安全标量明细（仅含计数、比例或编号）")
    first_seen_at: datetime = Field(description="首次触发时间")
    last_seen_at: datetime = Field(description="最近巡检命中时间")
    last_notified_at: datetime | None = Field(default=None, description="最近一次通知发送时间")


class PlatformOpsHealthRead(BaseModel):
    """平台运行状态汇总响应（GET /api/v1/platform/ops/health）。"""

    checked_at: datetime = Field(description="本次检查执行时间（UTC）")
    overall: HealthStatusLiteral = Field(description="整体健康级别：ok / warning / critical")
    components: list[OpsHealthComponentRead] = Field(description="全部健康检查组件明细")
    open_alerts: list[OpsOpenAlertRead] = Field(description="当前未恢复告警清单")
