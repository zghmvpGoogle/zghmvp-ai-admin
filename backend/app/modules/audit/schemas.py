"""审计查询与导出 Pydantic 模型（对齐 #100 审计接口契约）。"""

from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.platform.audit import AuditActorType, AuditOutcome
from app.db.tenant.audit import TenantAuditActorType, TenantAuditCategory, TenantAuditOutcome
from app.tasks.dispatch import TaskPayload, TenantTaskPayload

AUDIT_PLATFORM_RETENTION_TASK_NAME: Final[str] = "audit.platform_retention"
RETENTION_TENANT_FANOUT_TASK_NAME: Final[str] = "retention.tenant_fanout"
RETENTION_TENANT_SWEEP_TASK_NAME: Final[str] = "retention.tenant_sweep"


class PeriodicRetentionPayload(TaskPayload):
    """平台周期留存任务参数（v1，兼容 Procrastinate 周期调度附带的 timestamp）。"""

    payload_version: int = 1
    timestamp: int | None = None


class TenantRetentionSweepPayload(TenantTaskPayload):
    """单租户留存清理任务参数（v1）。"""

    payload_version: int = 1


class AuditDetailItem(BaseModel):
    """审计明细单字段展示项（经读时白名单复核与脱敏）。"""

    key: str = Field(description="明细字段键")
    label: str = Field(description="明细字段中文名")
    value: str | None = Field(default=None, description="脱敏后的文本值")


class PlatformAuditActor(BaseModel):
    """平台审计账号执行者摘要。"""

    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="登录账号")
    display_name: str = Field(description="显示姓名")


class PlatformAuditLogItem(BaseModel):
    """单条平台审计日志展示项。"""

    id: UUID = Field(description="审计记录编号")
    occurred_at: datetime = Field(description="发生时间（UTC）")
    actor_type: AuditActorType = Field(description="执行者类型：account / cli / system")
    actor: PlatformAuditActor | None = Field(default=None, description="账号执行者信息（cli/system 为 null）")
    actor_description: str | None = Field(default=None, description="CLI 或系统执行者中文说明")
    action: str = Field(description="审计动作码")
    action_label: str = Field(description="审计动作中文名")
    target_type: str = Field(description="操作对象类型")
    target_id: str | None = Field(default=None, description="操作对象编号")
    outcome: AuditOutcome = Field(description="操作结果：allowed / denied")
    denied_reason: str | None = Field(default=None, description="拒绝原因码")
    reason: str | None = Field(default=None, description="人工操作原因说明")
    request_id: str | None = Field(default=None, description="请求追踪编号")
    client_ip: str | None = Field(default=None, description="客户端 IP")
    detail: list[AuditDetailItem] = Field(description="经读时白名单复核与脱敏后的中文明细列表")


class PlatformAuditLogListResponse(BaseModel):
    """平台审计日志分页响应。"""

    items: list[PlatformAuditLogItem] = Field(description="当前页平台审计记录")
    total: int = Field(ge=0, description="符合条件的总记录数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="本页实际生效条数")


class PlatformAuditActionItem(BaseModel):
    action: str = Field(description="平台审计动作码")
    label: str = Field(description="动作中文名称")


class PlatformAuditActionListResponse(BaseModel):
    items: list[PlatformAuditActionItem] = Field(description="已登记平台审计动作选项列表")


class ExportPlatformAuditLogsRequest(BaseModel):
    """同步导出平台审计日志筛选参数。"""

    model_config = ConfigDict(extra="forbid")

    occurred_from: datetime = Field(description="起始时间（必填，跨度不超过 366 天）")
    occurred_to: datetime = Field(description="截止时间（必填，跨度不超过 366 天）")
    action: str | None = Field(default=None, max_length=100, description="按动作码精确筛选")
    actor_type: AuditActorType | None = Field(default=None, description="按执行者类型筛选")
    actor_account_id: UUID | None = Field(default=None, description="按执行账号编号筛选")
    target_type: str | None = Field(default=None, max_length=64, description="按目标类型筛选")
    target_id: str | None = Field(default=None, max_length=128, description="按目标编号筛选")
    outcome: AuditOutcome | None = Field(default=None, description="按操作结果筛选")
    request_id: str | None = Field(default=None, max_length=128, description="按请求追踪编号筛选")


class TenantAuditActor(BaseModel):
    """租户审计账号执行者摘要（租户库员工姓名与工号 + 平台库登录账号）。"""

    account_id: UUID | None = Field(default=None, description="平台账号编号")
    employee_id: UUID | None = Field(default=None, description="租户员工编号")
    username: str | None = Field(default=None, description="登录账号")
    display_name: str | None = Field(default=None, description="员工姓名")
    employee_no: str | None = Field(default=None, description="员工工号")


class TenantAuditEventItem(BaseModel):
    """单条租户审计日志展示项。"""

    id: UUID = Field(description="审计记录编号")
    occurred_at: datetime = Field(description="发生时间（UTC）")
    category: TenantAuditCategory = Field(description="审计类别：operation / authorization / data_access")
    actor_type: TenantAuditActorType = Field(description="执行者类型：account / system")
    actor: TenantAuditActor | None = Field(default=None, description="账号与员工执行者信息")
    actor_description: str | None = Field(default=None, description="系统执行者说明")
    action: str = Field(description="审计动作码")
    action_label: str = Field(description="审计动作中文名")
    target_type: str = Field(description="操作对象类型")
    target_id: str | None = Field(default=None, description="操作对象编号")
    outcome: TenantAuditOutcome = Field(description="操作结果：allowed / denied")
    denied_reason: str | None = Field(default=None, description="拒绝原因码")
    request_id: str | None = Field(default=None, description="请求追踪编号")
    detail: list[AuditDetailItem] = Field(description="经读时白名单复核与脱敏后的中文明细列表")


class TenantAuditEventListResponse(BaseModel):
    """租户审计日志分页响应。"""

    items: list[TenantAuditEventItem] = Field(description="当前页租户审计记录")
    total: int = Field(ge=0, description="符合条件的总记录数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="本页实际生效条数")


class TenantAuditActionItem(BaseModel):
    action: str = Field(description="租户审计动作码")
    label: str = Field(description="动作中文名称")
    category: TenantAuditCategory = Field(description="所属审计类别")


class TenantAuditActionListResponse(BaseModel):
    items: list[TenantAuditActionItem] = Field(description="已登记租户审计动作选项列表")


class ExportTenantAuditEventsRequest(BaseModel):
    """同步导出租户审计日志筛选参数。"""

    model_config = ConfigDict(extra="forbid")

    occurred_from: datetime = Field(description="起始时间（必填，跨度不超过 366 天）")
    occurred_to: datetime = Field(description="截止时间（必填，跨度不超过 366 天）")
    category: TenantAuditCategory | None = Field(default=None, description="按审计类别筛选")
    action: str | None = Field(default=None, max_length=100, description="按动作码精确筛选")
    actor_type: TenantAuditActorType | None = Field(default=None, description="按执行者类型筛选")
    actor_employee_id: UUID | None = Field(default=None, description="按执行员工编号筛选")
    target_type: str | None = Field(default=None, max_length=64, description="按目标类型筛选")
    target_id: str | None = Field(default=None, max_length=128, description="按目标编号筛选")
    outcome: TenantAuditOutcome | None = Field(default=None, description="按操作结果筛选")
    request_id: str | None = Field(default=None, max_length=128, description="按请求追踪编号筛选")
