"""文件管理模块接口入参与出参模型（只返回元数据，绝不返回存储键与物理路径）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.tenant.files import FileCategory, FileStatus, MultipartUploadStatus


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


class MultipartUploadCategory(StrEnum):
    """允许用户通过分片续传接口上传的租户文件类别。"""

    STAGED_UPLOAD = "staged_upload"
    ANNOUNCEMENT_ASSET = "announcement_asset"
    BUSINESS_ATTACHMENT = "business_attachment"


class InitMultipartUploadRequest(BaseModel):
    """初始化分片上传会话请求体。"""

    model_config = ConfigDict(extra="forbid")

    category: MultipartUploadCategory = Field(
        default=MultipartUploadCategory.STAGED_UPLOAD,
        description="上传文件目标类别（暂存上传、公告素材或业务附件）",
    )
    original_name: str = Field(min_length=1, max_length=255, description="原始文件名（须含白名单扩展名）")
    declared_mime_type: str | None = Field(default=None, max_length=128, description="客户端声明的 MIME 类型")
    total_size_bytes: int = Field(gt=0, description="待上传文件总字节数")
    part_size_bytes: int = Field(
        default=5 * 1024 * 1024,
        ge=65_536,
        le=20_971_520,
        description="单片字节大小（64 KB 至 20 MB，默认 5 MB）",
    )
    expected_sha256: str | None = Field(
        default=None,
        description="可选的整文件预期 SHA-256（64 位十六进制）",
    )

    @field_validator("expected_sha256")
    @classmethod
    def _normalize_sha256(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        if not cleaned:
            return None
        if len(cleaned) != 64 or any(ch not in "0123456789abcdef" for ch in cleaned):
            raise ValueError("expected_sha256 必须为 64 位十六进制字符串")
        return cleaned

    @field_validator("declared_mime_type")
    @classmethod
    def _strip_mime(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip().lower()
        return cleaned or None


class InitMultipartUploadResponse(BaseModel):
    """初始化分片上传会话响应。"""

    session_id: UUID = Field(description="分片上传会话编号")
    category: MultipartUploadCategory = Field(description="目标文件类别")
    original_name: str = Field(description="净化后的原始文件名")
    extension: str = Field(description="文件扩展名（小写）")
    total_size_bytes: int = Field(gt=0, description="文件总大小（字节）")
    part_size_bytes: int = Field(ge=65_536, description="单片大小（字节）")
    total_parts: int = Field(ge=1, description="总分片数")
    status: MultipartUploadStatus = Field(description="当前会话状态")
    expires_at: datetime = Field(description="上传会话过期时间")


class MultipartUploadedPartItem(BaseModel):
    """已上传分片摘要（用于断点续传查询）。"""

    part_number: int = Field(ge=1, description="分片序号（从 1 开始）")
    size_bytes: int = Field(gt=0, description="该分片字节数")
    sha256: str = Field(description="该分片内容 SHA-256 摘要")
    uploaded_at: datetime = Field(description="该分片上传完成时间")


class UploadMultipartPartResponse(MultipartUploadedPartItem):
    """单片上传完成响应。"""

    session_id: UUID = Field(description="所属上传会话编号")


class MultipartUploadSessionResponse(BaseModel):
    """查询分片上传会话与已上传分片进度响应。"""

    session_id: UUID = Field(description="分片上传会话编号")
    category: MultipartUploadCategory = Field(description="目标文件类别")
    original_name: str = Field(description="净化后的原始文件名")
    extension: str = Field(description="文件扩展名（小写）")
    declared_mime_type: str | None = Field(default=None, description="客户端声明的 MIME 类型")
    total_size_bytes: int = Field(gt=0, description="文件总大小（字节）")
    part_size_bytes: int = Field(ge=65_536, description="单片大小（字节）")
    total_parts: int = Field(ge=1, description="总分片数")
    expected_sha256: str | None = Field(default=None, description="可选预期整文件 SHA-256")
    status: MultipartUploadStatus = Field(description="当前会话状态")
    result_file_id: UUID | None = Field(default=None, description="合并完成后生成的 StoredFile 文件编号")
    expires_at: datetime = Field(description="上传会话过期时间")
    created_at: datetime = Field(description="会话创建时间")
    uploaded_parts: list[MultipartUploadedPartItem] = Field(description="已上传完成的分片列表（按分片序号升序）")


class CompleteMultipartUploadResponse(BaseModel):
    """合并分片完成并落盘为 StoredFile 的响应。"""

    session_id: UUID = Field(description="分片上传会话编号")
    file_id: UUID = Field(description="落盘后的文件编号")
    category: FileCategory = Field(description="文件类别")
    status: FileStatus = Field(description="文件状态（staged）")
    original_name: str = Field(description="净化后的原始文件名")
    extension: str = Field(description="文件扩展名（小写）")
    mime_type: str = Field(description="服务端内容嗅探识别出的真实 MIME 类型")
    size_bytes: int = Field(gt=0, description="合并后的整文件大小（字节）")
    sha256: str = Field(description="整文件 SHA-256 摘要")
    created_at: datetime = Field(description="文件落盘时间")


class AbortMultipartUploadResponse(BaseModel):
    """取消分片上传会话并释放预占配额的响应。"""

    session_id: UUID = Field(description="已取消的分片上传会话编号")
    status: MultipartUploadStatus = Field(description="会话终态（aborted）")
    released_bytes: int = Field(ge=0, description="本次释放回租户存储配额的字节数")


__all__ = [
    "AbortMultipartUploadResponse",
    "CompleteMultipartUploadResponse",
    "FileBoundObjectSummary",
    "FileCategory",
    "FileListSort",
    "FileOwnerSummary",
    "FileStatus",
    "InitMultipartUploadRequest",
    "InitMultipartUploadResponse",
    "ListTenantFilesQuery",
    "MultipartUploadCategory",
    "MultipartUploadSessionResponse",
    "MultipartUploadStatus",
    "MultipartUploadedPartItem",
    "StorageCategoryUsageItem",
    "TenantFileListItem",
    "TenantFileListResponse",
    "TenantStorageUsageResponse",
    "UploadMultipartPartResponse",
]
