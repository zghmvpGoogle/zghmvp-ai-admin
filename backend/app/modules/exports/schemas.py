"""正式导出公共响应契约与异步生成任务载荷模型（ADR 0004）。"""

from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, Field

from app.db.tenant.exports import ExportJobStatus, ExportScope
from app.tasks.dispatch import TenantTaskPayload

EXPORT_GENERATE_TASK_NAME: Final[str] = "exports.generate"
XLSX_MEDIA_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class ExportGeneratePayload(TenantTaskPayload):
    """正式导出异步生成任务 v1 载荷（经租户发件箱转交至 Procrastinate 执行）。"""

    export_id: UUID = Field(description="导出任务编号")


class ExportJobResponse(BaseModel):
    """正式导出任务状态响应模型（供创建导出、轮询进度共用）。"""

    export_id: UUID = Field(description="导出任务编号")
    scope: ExportScope = Field(description="导出范围：current_page（当前页）或 all_filtered（当前筛选全部）")
    status: ExportJobStatus = Field(description="任务状态：queued / running / ready / empty / failed")
    row_count: int | None = Field(default=None, ge=0, description="符合导出资格的数据行数")
    file_name: str | None = Field(default=None, description="下载展示中文文件名（如 员工列表_20261205.xlsx）")
    created_at: datetime = Field(description="导出发起时间（UTC）")
    finished_at: datetime | None = Field(default=None, description="导出完成或失败时间（UTC）")
    expires_at: datetime | None = Field(default=None, description="导出文件到期失效时间（UTC）")
    error_message: str | None = Field(default=None, description="失败中文原因（不含内部文件路径）")


__all__ = [
    "EXPORT_GENERATE_TASK_NAME",
    "XLSX_MEDIA_TYPE",
    "ExportGeneratePayload",
    "ExportJobResponse",
    "ExportJobStatus",
    "ExportScope",
]
