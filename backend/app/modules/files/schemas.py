"""文件管理模块接口入参与出参模型（只返回元数据，绝不返回存储键与物理路径）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.tenant.files import FileCategory, FileStatus


class FileListSort(StrEnum):
    """租户文件清单排序方式。"""

    CREATED_AT_DESC = "created_at_desc"
    CREATED_AT_ASC = "created_at_asc"
    SIZE_DESC = "size_desc"
    SIZE_ASC = "size_asc"


class StorageCategoryUsageItem(BaseModel):
    category: FileCategory = Field(description="文件类别")
    bytes: int = Field(ge=0, description="该类别当前占用字节数")
    count: int = Field(ge=0, description="该类别当前未清理文件数")


class TenantStorageUsageResponse(BaseModel):
    used_bytes: int = Field(ge=0, description="当前已用存储字节数")
    quota_bytes: int = Field(ge=0, description="当前套餐存储配额字节数")
    file_count: int = Field(ge=0, description="当前未清理文件总数")
    by_category: list[StorageCategoryUsageItem] = Field(description="按文件类别汇总的存储占用分布")
    calibrated_at: datetime | None = Field(default=None, description="最近一次存储用量校准时间")


class FileOwnerSummary(BaseModel):
    employee_id: UUID | None = Field(default=None, description="所有者员工编号（系统文件为 null）")
    display_name: str = Field(description="所有者姓名（系统文件显示“系统”）")
    employee_no: str | None = Field(default=None, description="所有者员工工号（系统文件为 null）")


class FileBoundObjectSummary(BaseModel):
    object_type: str = Field(description="绑定业务对象类型，如 export_job")
    object_id: str = Field(description="绑定业务对象编号")


class TenantFileListItem(BaseModel):
    file_id: UUID = Field(description="文件编号")
    category: FileCategory = Field(description="文件类别")
    status: FileStatus = Field(description="文件状态")
    original_name: str = Field(description="净化后的原始文件名")
    extension: str = Field(description="文件扩展名（小写）")
    size_bytes: int = Field(ge=0, description="文件大小（字节）")
    owner: FileOwnerSummary = Field(description="文件所有者摘要")
    bound_object: FileBoundObjectSummary | None = Field(default=None, description="绑定业务对象（未绑定为 null）")
    created_at: datetime = Field(description="创建时间")
    purge_after: datetime | None = Field(default=None, description="计划物理清理时间")


class TenantFileListResponse(BaseModel):
    items: list[TenantFileListItem] = Field(description="当前页文件元数据列表")
    total: int = Field(ge=0, description="符合条件的文件总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="当前每页条数")


class ListTenantFilesQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: FileCategory | None = Field(default=None, description="按文件类别筛选")
    status: FileStatus | None = Field(default=None, description="按文件状态筛选")
    owner_employee_id: UUID | None = Field(default=None, description="按所有者员工编号筛选")
    keyword: str | None = Field(default=None, max_length=100, description="按原始文件名模糊搜索")
    created_from: datetime | None = Field(default=None, description="创建时间起始（含）")
    created_to: datetime | None = Field(default=None, description="创建时间截止（含）")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=20, ge=1, description="每页条数（超出全站上限自动截断）")
    sort: FileListSort = Field(default=FileListSort.CREATED_AT_DESC, description="排序方式")


__all__ = [
    "FileBoundObjectSummary",
    "FileCategory",
    "FileListSort",
    "FileOwnerSummary",
    "FileStatus",
    "ListTenantFilesQuery",
    "StorageCategoryUsageItem",
    "TenantFileListItem",
    "TenantFileListResponse",
    "TenantStorageUsageResponse",
]
