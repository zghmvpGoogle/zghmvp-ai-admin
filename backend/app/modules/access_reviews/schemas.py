"""租户季度权限复核模块接口入参与出参模型及周期任务参数契约（v2 S7B-2）。"""

from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.tenant.access_reviews import (
    AccessReviewCampaignStatus,
    AccessReviewDecision,
    AccessReviewGrantKind,
    AccessReviewTriggerMode,
)
from app.tasks.dispatch import TaskPayload

ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME: Final[str] = "access_review.quarterly_sweep"
INACTIVE_MEMBER_SWEEP_TASK_NAME: Final[str] = "security.inactive_member_sweep"


class PeriodicAccessReviewPayload(TaskPayload):
    """季度权限复核与非活跃成员巡检周期任务 v1 参数模型（兼容 Procrastinate 周期 timestamp）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    payload_version: int = Field(default=1, ge=1)
    timestamp: int | None = None


class CreateAccessReviewCampaignRequest(BaseModel):
    """手动发起权限复核批次请求体。"""

    model_config = ConfigDict(extra="forbid")

    period_code: str | None = Field(
        default=None,
        max_length=32,
        description="复核周期编码（留空时自动生成当前季度编码，如 2026-Q4）",
    )
    title: str | None = Field(
        default=None,
        max_length=120,
        description="复核批次标题（留空时按周期编码自动生成中文标题）",
    )

    @field_validator("period_code", "title")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class CancelAccessReviewCampaignRequest(BaseModel):
    """取消进行中权限复核批次请求体（带乐观锁版本号）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1, description="期望的当前复核批次版本号")


class DecideAccessReviewItemRequest(BaseModel):
    """对单条权限复核明细提交保留或收回决定请求体。"""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["retain", "revoke"] = Field(description="复核决定：retain（保留）或 revoke（收回）")
    note: str | None = Field(default=None, max_length=200, description="可选复核说明（最多 200 字）")

    @field_validator("note")
    @classmethod
    def _strip_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ListAccessReviewCampaignsQuery(BaseModel):
    """分页查询权限复核批次列表筛选参数。"""

    model_config = ConfigDict(extra="forbid")

    status: AccessReviewCampaignStatus | None = Field(default=None, description="按批次状态筛选")
    trigger_mode: AccessReviewTriggerMode | None = Field(default=None, description="按触发方式筛选")
    period_code: str | None = Field(default=None, max_length=32, description="按周期编码精确或前缀筛选")
    keyword: str | None = Field(default=None, max_length=100, description="按批次标题或周期编码模糊搜索")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=20, ge=1, description="每页条数（超出全站上限自动截断）")


class ListAccessReviewItemsQuery(BaseModel):
    """分页查询指定复核批次明细条目筛选参数。"""

    model_config = ConfigDict(extra="forbid")

    decision: AccessReviewDecision | None = Field(default=None, description="按复核决定状态筛选")
    grant_kind: AccessReviewGrantKind | None = Field(default=None, description="按授权来源类型筛选")
    keyword: str | None = Field(default=None, max_length=100, description="按主体姓名、工号或授权标签模糊搜索")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=20, ge=1, description="每页条数（超出全站上限自动截断）")


class AccessReviewCampaignListItem(BaseModel):
    """权限复核批次列表项。"""

    campaign_id: UUID = Field(description="复核批次编号")
    period_code: str = Field(description="复核周期编码，如 2026-Q4")
    title: str = Field(description="复核批次标题")
    trigger_mode: AccessReviewTriggerMode = Field(description="触发方式：定时生成或手动发起")
    status: AccessReviewCampaignStatus = Field(description="当前批次状态")
    total_items: int = Field(ge=0, description="本批次总复核条目数")
    decided_items: int = Field(ge=0, description="本批次已完成复核条目数")
    pending_items: int = Field(ge=0, description="本批次待复核条目数")
    version: int = Field(ge=1, description="乐观锁版本号")
    created_by_employee_id: UUID | None = Field(default=None, description="发起人员工编号（定时自动发起为空）")
    created_by_display_name: str | None = Field(default=None, description="发起人姓名（定时自动发起显示系统）")
    completed_at: datetime | None = Field(default=None, description="完成时间")
    created_at: datetime = Field(description="发起时间")
    updated_at: datetime = Field(description="最近更新时间")


class AccessReviewCampaignListResponse(BaseModel):
    """权限复核批次分页响应。"""

    items: list[AccessReviewCampaignListItem] = Field(description="当前页复核批次列表")
    total: int = Field(ge=0, description="符合条件的批次总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="当前每页条数")


class AccessReviewCampaignDetail(AccessReviewCampaignListItem):
    """权限复核批次详情（附加当前用户数据范围内的明细统计）。"""

    visible_total_items: int = Field(ge=0, description="当前用户管辖范围内可见条目总数")
    visible_decided_items: int = Field(ge=0, description="当前用户管辖范围内已复核条目数")
    visible_pending_items: int = Field(ge=0, description="当前用户管辖范围内待复核条目数")
    visible_retained_items: int = Field(ge=0, description="当前用户管辖范围内确认保留条目数")
    visible_revoked_items: int = Field(ge=0, description="当前用户管辖范围内确认收回条目数")


class AccessReviewItemView(BaseModel):
    """单条权限复核明细视图。"""

    item_id: UUID = Field(description="复核条目编号")
    campaign_id: UUID = Field(description="所属复核批次编号")
    subject_employee_id: UUID = Field(description="被复核主体员工编号")
    subject_display_name: str = Field(description="被复核主体名称")
    subject_type: str = Field(description="主体类型：member（成员）或 service（服务账号）")
    subject_employee_no: str | None = Field(default=None, description="被复核成员工号（服务账号为空）")
    department_id: UUID = Field(description="授权生效部门域编号")
    department_name: str = Field(description="授权生效部门域名称")
    grant_kind: AccessReviewGrantKind = Field(description="底层授权来源类型")
    grant_ref_id: UUID = Field(description="底层授权记录编号")
    grant_label: str = Field(description="授权摘要中文描述")
    decision: AccessReviewDecision = Field(description="当前复核决定")
    decided_by_employee_id: UUID | None = Field(default=None, description="复核人员工编号（系统自动保留为空）")
    decided_by_display_name: str | None = Field(default=None, description="复核人姓名")
    decision_note: str | None = Field(default=None, description="复核备注说明")
    decided_at: datetime | None = Field(default=None, description="复核确认时间")
    revoke_applied: bool = Field(description="选择收回时是否实际删除了底层授权记录")
    can_decide: bool = Field(description="当前登录用户是否可对该条目提交复核决定（排除自审与已结条目）")
    created_at: datetime = Field(description="快照生成时间")


class AccessReviewItemListResponse(BaseModel):
    """权限复核明细分页响应。"""

    items: list[AccessReviewItemView] = Field(description="当前页权限复核明细列表")
    total: int = Field(ge=0, description="当前用户可见范围内符合条件的明细总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="当前每页条数")


class DecideAccessReviewItemResponse(BaseModel):
    """提交单条权限复核决定后的响应（返回更新后的条目与批次进度）。"""

    item: AccessReviewItemView = Field(description="已更新的复核明细条目")
    campaign: AccessReviewCampaignListItem = Field(description="同步更新后的复核批次进度")


__all__ = [
    "ACCESS_REVIEW_QUARTERLY_SWEEP_TASK_NAME",
    "INACTIVE_MEMBER_SWEEP_TASK_NAME",
    "AccessReviewCampaignDetail",
    "AccessReviewCampaignListItem",
    "AccessReviewCampaignListResponse",
    "AccessReviewCampaignStatus",
    "AccessReviewDecision",
    "AccessReviewGrantKind",
    "AccessReviewItemListResponse",
    "AccessReviewItemView",
    "AccessReviewTriggerMode",
    "CancelAccessReviewCampaignRequest",
    "CreateAccessReviewCampaignRequest",
    "DecideAccessReviewItemRequest",
    "DecideAccessReviewItemResponse",
    "ListAccessReviewCampaignsQuery",
    "ListAccessReviewItemsQuery",
    "PeriodicAccessReviewPayload",
]
