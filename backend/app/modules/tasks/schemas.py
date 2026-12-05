"""任务中心 Pydantic 模型（对齐 #100 TaskItem 契约）。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.core.task_types import TaskStatus

type TaskResultActionType = Literal["download_export", "open_tenant_progress"]


class TaskProgressInfo(BaseModel):
    """任务进度结构。"""

    done: int = Field(ge=0, description="已完成数量")
    total: int | None = Field(default=None, ge=0, description="已知总数（未知时为 null）")
    percent: int | None = Field(default=None, ge=0, le=100, description="整数完成百分比（0–100，未知为 null）")


class TaskResultAction(BaseModel):
    """任务成功后的界面跳转/下载动作声明。"""

    type: TaskResultActionType = Field(description="动作类型：download_export 或 open_tenant_progress")
    subject_id: str = Field(description="动作目标业务对象编号")


class TaskInitiatorSummary(BaseModel):
    """任务发起人展示摘要。"""

    account_id: UUID = Field(description="发起人平台账号编号")
    display_name: str = Field(description="发起人显示姓名")


class TaskItem(BaseModel):
    """任务中心单条任务契约模型。"""

    task_id: UUID = Field(description="任务编号（等于业务操作编号 business_op_id）")
    kind: str = Field(description="已登记任务类型键")
    kind_label: str = Field(description="任务类型中文名称")
    title: str = Field(description="任务中文短标题")
    status: TaskStatus = Field(description="任务当前状态：queued / running / succeeded / failed")
    progress: TaskProgressInfo = Field(description="进度信息")
    stage_label: str | None = Field(default=None, description="当前阶段中文描述")
    error_message: str | None = Field(default=None, description="失败中文提示（不含异常堆栈或敏感信息）")
    retryable: bool = Field(description="失败后是否允许手动重试")
    retry_operation: str | None = Field(
        default=None,
        description="允许手动重试时对应的接口 operationId（不可重试或非失败状态为 null）",
    )
    result_action: TaskResultAction | None = Field(
        default=None,
        description="任务成功后的交互动作（未成功或无动作时为 null）",
    )
    subject_type: str | None = Field(default=None, description="关联业务对象类型")
    subject_id: str | None = Field(default=None, description="关联业务对象编号")
    initiator: TaskInitiatorSummary | None = Field(default=None, description="任务发起人摘要")
    run_no: int = Field(ge=1, description="人工重跑序号（从 1 开始）")
    attempts: int = Field(ge=0, description="累计执行尝试次数")
    state_version: int = Field(ge=1, description="任务状态单调递增版本号")
    created_at: datetime = Field(description="任务创建时间（UTC）")
    started_at: datetime | None = Field(default=None, description="首次开始执行时间（UTC）")
    finished_at: datetime | None = Field(default=None, description="结束时间（UTC）")


class TaskListResponse(BaseModel):
    """任务中心分页响应。"""

    items: list[TaskItem] = Field(description="当前页任务列表")
    total: int = Field(ge=0, description="符合条件的总任务数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="本页实际生效条数")
