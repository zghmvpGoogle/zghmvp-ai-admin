"""功能套餐领域接口入参与出参模型。"""

import re
from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.db.platform.plans import (
    DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
    DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
    DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
    DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
    DEFAULT_MAX_ANALYSIS_PROJECTS,
    DEFAULT_MAX_ANALYSIS_SCHEDULES,
    DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_USERS,
    DEFAULT_STORAGE_QUOTA_GB,
    PlanStatus,
)

PLAN_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{1,31}$"
_PLAN_CODE_RE: Final[re.Pattern[str]] = re.compile(r"\A[a-z][a-z0-9_]{1,31}\Z")

MAX_USERS_MIN: Final[int] = 1
MAX_USERS_MAX: Final[int] = 100_000
STORAGE_QUOTA_GB_MIN: Final[int] = 1
STORAGE_QUOTA_GB_MAX: Final[int] = 10_240
MAX_CONCURRENT_TASKS_MIN: Final[int] = 1
MAX_CONCURRENT_TASKS_MAX: Final[int] = 50
AI_MONTHLY_TOKEN_QUOTA_MIN: Final[int] = 0
AI_MONTHLY_TOKEN_QUOTA_MAX: Final[int] = 10_000_000_000
AI_REQUESTS_PER_USER_PER_MINUTE_MIN: Final[int] = 1
AI_REQUESTS_PER_USER_PER_MINUTE_MAX: Final[int] = 600
MAX_ANALYSIS_PROJECTS_MIN: Final[int] = 1
MAX_ANALYSIS_PROJECTS_MAX: Final[int] = 10_000
MAX_ANALYSIS_CONCURRENT_RUNS_MIN: Final[int] = 1
MAX_ANALYSIS_CONCURRENT_RUNS_MAX: Final[int] = 100
MAX_ANALYSIS_SCHEDULES_MIN: Final[int] = 0
MAX_ANALYSIS_SCHEDULES_MAX: Final[int] = 1_000
MAX_ANALYSIS_SHARE_LINKS_MIN: Final[int] = 0
MAX_ANALYSIS_SHARE_LINKS_MAX: Final[int] = 1_000
ANALYSIS_HISTORY_RETENTION_DAYS_MIN: Final[int] = 7
ANALYSIS_HISTORY_RETENTION_DAYS_MAX: Final[int] = 3_650


def _validate_plan_name(value: str) -> str:
    if "\x00" in value:
        raise ValueError("套餐名称不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        raise ValueError("套餐名称不能为空")
    if len(stripped) > 64:
        raise ValueError("套餐名称长度不能超过 64 个字符")
    return stripped


class PlanQuotasInput(BaseModel):
    """功能套餐 5 项资源配额入参模型（附 OpenAPI 默认值与范围约束，前端表单据此预填）。"""

    model_config = ConfigDict(extra="forbid")

    max_users: StrictInt = Field(
        default=DEFAULT_MAX_USERS,
        ge=MAX_USERS_MIN,
        le=MAX_USERS_MAX,
        description="最大用户数上限（1–100000，默认 200）",
    )
    storage_quota_gb: StrictInt = Field(
        default=DEFAULT_STORAGE_QUOTA_GB,
        ge=STORAGE_QUOTA_GB_MIN,
        le=STORAGE_QUOTA_GB_MAX,
        description="存储空间配额（GB，1–10240，默认 10）",
    )
    max_concurrent_tasks: StrictInt = Field(
        default=DEFAULT_MAX_CONCURRENT_TASKS,
        ge=MAX_CONCURRENT_TASKS_MIN,
        le=MAX_CONCURRENT_TASKS_MAX,
        description="最大并发任务数（1–50，默认 5）",
    )
    ai_monthly_token_quota: StrictInt = Field(
        default=DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
        ge=AI_MONTHLY_TOKEN_QUOTA_MIN,
        le=AI_MONTHLY_TOKEN_QUOTA_MAX,
        description="AI 月度 Token 配额（0–10000000000，默认 5000000）",
    )
    ai_requests_per_user_per_minute: StrictInt = Field(
        default=DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
        ge=AI_REQUESTS_PER_USER_PER_MINUTE_MIN,
        le=AI_REQUESTS_PER_USER_PER_MINUTE_MAX,
        description="单用户每分钟 AI 请求上限（1–600，默认 10）",
    )
    max_analysis_projects: StrictInt = Field(
        default=DEFAULT_MAX_ANALYSIS_PROJECTS,
        ge=MAX_ANALYSIS_PROJECTS_MIN,
        le=MAX_ANALYSIS_PROJECTS_MAX,
        description="最大活跃分析项目数上限（1–10000，默认 50）",
    )
    max_analysis_concurrent_runs: StrictInt = Field(
        default=DEFAULT_MAX_ANALYSIS_CONCURRENT_RUNS,
        ge=MAX_ANALYSIS_CONCURRENT_RUNS_MIN,
        le=MAX_ANALYSIS_CONCURRENT_RUNS_MAX,
        description="租户最大分析并发运行上限（1–100，默认 6）",
    )
    max_analysis_schedules: StrictInt = Field(
        default=DEFAULT_MAX_ANALYSIS_SCHEDULES,
        ge=MAX_ANALYSIS_SCHEDULES_MIN,
        le=MAX_ANALYSIS_SCHEDULES_MAX,
        description="最大启用后台分析调度数上限（0–1000，默认 20）",
    )
    max_analysis_share_links: StrictInt = Field(
        default=DEFAULT_MAX_ANALYSIS_SHARE_LINKS,
        ge=MAX_ANALYSIS_SHARE_LINKS_MIN,
        le=MAX_ANALYSIS_SHARE_LINKS_MAX,
        description="最大有效外部只读分享链接数上限（0–1000，默认 20）",
    )
    analysis_history_retention_days: StrictInt = Field(
        default=DEFAULT_ANALYSIS_HISTORY_RETENTION_DAYS,
        ge=ANALYSIS_HISTORY_RETENTION_DAYS_MIN,
        le=ANALYSIS_HISTORY_RETENTION_DAYS_MAX,
        description="分析画布历史版本留存天数（7–3650，默认 90）",
    )


class PlanQuotas(BaseModel):
    """功能套餐 10 项资源配额出参模型（基础 5 项 + Q55 分析 5 项，全量必填）。"""

    max_users: int = Field(ge=MAX_USERS_MIN, le=MAX_USERS_MAX, description="最大用户数上限")
    storage_quota_gb: int = Field(ge=STORAGE_QUOTA_GB_MIN, le=STORAGE_QUOTA_GB_MAX, description="存储空间配额（GB）")
    max_concurrent_tasks: int = Field(
        ge=MAX_CONCURRENT_TASKS_MIN, le=MAX_CONCURRENT_TASKS_MAX, description="最大并发任务数"
    )
    ai_monthly_token_quota: int = Field(
        ge=AI_MONTHLY_TOKEN_QUOTA_MIN, le=AI_MONTHLY_TOKEN_QUOTA_MAX, description="AI 月度 Token 配额"
    )
    ai_requests_per_user_per_minute: int = Field(
        ge=AI_REQUESTS_PER_USER_PER_MINUTE_MIN,
        le=AI_REQUESTS_PER_USER_PER_MINUTE_MAX,
        description="单用户每分钟 AI 请求上限",
    )
    max_analysis_projects: int = Field(
        ge=MAX_ANALYSIS_PROJECTS_MIN, le=MAX_ANALYSIS_PROJECTS_MAX, description="最大活跃分析项目数上限"
    )
    max_analysis_concurrent_runs: int = Field(
        ge=MAX_ANALYSIS_CONCURRENT_RUNS_MIN,
        le=MAX_ANALYSIS_CONCURRENT_RUNS_MAX,
        description="租户最大分析并发运行上限",
    )
    max_analysis_schedules: int = Field(
        ge=MAX_ANALYSIS_SCHEDULES_MIN, le=MAX_ANALYSIS_SCHEDULES_MAX, description="最大启用后台分析调度数上限"
    )
    max_analysis_share_links: int = Field(
        ge=MAX_ANALYSIS_SHARE_LINKS_MIN, le=MAX_ANALYSIS_SHARE_LINKS_MAX, description="最大有效外部分享链接数上限"
    )
    analysis_history_retention_days: int = Field(
        ge=ANALYSIS_HISTORY_RETENTION_DAYS_MIN,
        le=ANALYSIS_HISTORY_RETENTION_DAYS_MAX,
        description="分析画布历史版本留存天数",
    )


class CreatePlanRequest(BaseModel):
    """新建功能套餐请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=32,
        pattern=PLAN_CODE_PATTERN,
        description="套餐编码（2–32 位小写字母、数字、下划线，以小写字母开头，全平台唯一且创建后不可修改）",
    )
    name: str = Field(
        min_length=1,
        max_length=64,
        description="套餐名称（1–64 字，去除首尾空白后非空）",
    )
    permission_codes: list[str] = Field(
        default_factory=list,
        description="套餐包含的租户类功能权限码集合（仅接受权限目录中已登记的租户类权限码）",
    )
    quotas: PlanQuotasInput = Field(
        default_factory=PlanQuotasInput,
        description="套餐资源配额（不传或省略部分字段时按默认值预填）",
    )

    @field_validator("code")
    @classmethod
    def _validate_code_strict(cls, value: str) -> str:
        if not _PLAN_CODE_RE.fullmatch(value):
            raise ValueError("套餐编码须为 2–32 位小写字母、数字或下划线，且以小写字母开头")
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_plan_name(value)


class UpdatePlanRequest(BaseModel):
    """编辑功能套餐请求体（编码不可修改，需携带当前版本号进行乐观锁校验）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1,
        max_length=64,
        description="套餐名称（1–64 字，去除首尾空白后非空）",
    )
    permission_codes: list[str] = Field(
        description="套餐包含的租户类功能权限码集合（仅接受权限目录中已登记的租户类权限码）",
    )
    quotas: PlanQuotasInput = Field(
        description="套餐资源配额",
    )
    version: StrictInt = Field(
        ge=1,
        description="当前套餐版本号（乐观锁，不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_plan_name(value)


class UpdatePlanStatusRequest(BaseModel):
    """停用或启用功能套餐请求体。"""

    model_config = ConfigDict(extra="forbid")

    status: PlanStatus = Field(description="目标套餐状态（enabled / disabled）")


class PlanListItem(BaseModel):
    """功能套餐列表行响应模型。"""

    plan_id: UUID = Field(description="功能套餐编号")
    code: str = Field(description="套餐编码（全平台唯一，创建后不可修改）")
    name: str = Field(description="套餐名称")
    status: PlanStatus = Field(description="套餐状态（enabled / disabled）")
    permission_count: int = Field(ge=0, description="包含的功能权限码数量")
    quotas: PlanQuotas = Field(description="套餐 5 项资源配额")
    tenant_count: int = Field(ge=0, description="已绑定该套餐的租户数量")
    updated_at: datetime = Field(description="最后更新时间（UTC）")


class PlanDetailResponse(PlanListItem):
    """功能套餐详情响应模型。"""

    permission_codes: list[str] = Field(description="套餐包含的功能权限码列表（按字典序排列）")
    version: int = Field(ge=1, description="乐观锁版本号")


class PlanListResponse(BaseModel):
    """功能套餐分页列表响应模型。"""

    items: list[PlanListItem] = Field(description="当前页套餐列表（按编码升序）")
    total: int = Field(ge=0, description="符合条件的功能套餐总数")
    page: int = Field(ge=1, description="当前页码（从 1 开始）")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超出全站上限按上限截断）")


class PlanPermissionOptionItem(BaseModel):
    """单个可选租户权限码条目。"""

    code: str = Field(description="权限码")
    title: str = Field(description="权限中文名")


class PlanPermissionOptionGroup(BaseModel):
    """按模块分组的可选租户权限码。"""

    module: str = Field(description="所属模块键")
    module_title: str = Field(description="所属模块中文名")
    permissions: list[PlanPermissionOptionItem] = Field(description="该模块下的可选租户权限码列表")


__all__ = [
    "AI_MONTHLY_TOKEN_QUOTA_MAX",
    "AI_MONTHLY_TOKEN_QUOTA_MIN",
    "AI_REQUESTS_PER_USER_PER_MINUTE_MAX",
    "AI_REQUESTS_PER_USER_PER_MINUTE_MIN",
    "ANALYSIS_HISTORY_RETENTION_DAYS_MAX",
    "ANALYSIS_HISTORY_RETENTION_DAYS_MIN",
    "MAX_ANALYSIS_CONCURRENT_RUNS_MAX",
    "MAX_ANALYSIS_CONCURRENT_RUNS_MIN",
    "MAX_ANALYSIS_PROJECTS_MAX",
    "MAX_ANALYSIS_PROJECTS_MIN",
    "MAX_ANALYSIS_SCHEDULES_MAX",
    "MAX_ANALYSIS_SCHEDULES_MIN",
    "MAX_ANALYSIS_SHARE_LINKS_MAX",
    "MAX_ANALYSIS_SHARE_LINKS_MIN",
    "MAX_CONCURRENT_TASKS_MAX",
    "MAX_CONCURRENT_TASKS_MIN",
    "MAX_USERS_MAX",
    "MAX_USERS_MIN",
    "PLAN_CODE_PATTERN",
    "STORAGE_QUOTA_GB_MAX",
    "STORAGE_QUOTA_GB_MIN",
    "CreatePlanRequest",
    "PlanDetailResponse",
    "PlanListItem",
    "PlanListResponse",
    "PlanPermissionOptionGroup",
    "PlanPermissionOptionItem",
    "PlanQuotas",
    "PlanQuotasInput",
    "PlanStatus",
    "UpdatePlanRequest",
    "UpdatePlanStatusRequest",
]
