"""租户文件管理路由：只读存储用量与文件元数据清单（单一标签 files，不提供下载他人文件接口）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, Request, status

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import FILE_ITEM_READ, FILE_ITEM_UPLOAD
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import (
    PlatformSessionDep,
    SettingsDep,
    TenantCrossDbReadSessions,
    TenantReadSession,
    TenantWriteSession,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.files import service
from app.modules.files.schemas import (
    AbortMultipartUploadResponse,
    CompleteMultipartUploadResponse,
    FileBoundObjectSummary,
    FileCategory,
    FileOwnerSummary,
    FileStatus,
    InitMultipartUploadRequest,
    InitMultipartUploadResponse,
    ListTenantFilesQuery,
    MultipartUploadCategory,
    MultipartUploadedPartItem,
    MultipartUploadSessionResponse,
    MultipartUploadStatus,
    StorageCategoryUsageItem,
    TenantFileListItem,
    TenantFileListResponse,
    TenantStorageUsageResponse,
    UploadMultipartPartResponse,
)

router = APIRouter(prefix="/tenant/files", tags=["files"])

_SAMPLE_FILE_ID = UUID("00000000-0000-4000-8000-000000000701")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_EXPORT_ID = "00000000-0000-4000-8000-000000000601"
_SAMPLE_CREATED_AT = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
_SAMPLE_PURGE_AT = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="创建起始时间不能晚于截止时间",
    detail={
        "fields": [
            {
                "loc": ["query", "created_from"],
                "code": "invalid_time_range",
                "message": "创建起始时间不能晚于截止时间",
            }
        ]
    },
)

_USAGE_EXAMPLE = TenantStorageUsageResponse(
    used_bytes=204800,
    quota_bytes=10 * 1024 * 1024 * 1024,
    file_count=3,
    by_category=[
        StorageCategoryUsageItem(category=FileCategory.EXPORT, bytes=204800, count=3),
    ],
    calibrated_at=_SAMPLE_CREATED_AT,
)

_FILES_LIST_EXAMPLE = TenantFileListResponse(
    items=[
        TenantFileListItem(
            file_id=_SAMPLE_FILE_ID,
            category=FileCategory.EXPORT,
            status=FileStatus.BOUND,
            original_name="员工列表_20261205_100000.xlsx",
            extension="xlsx",
            size_bytes=68200,
            owner=FileOwnerSummary(employee_id=_SAMPLE_EMP_ID, display_name="员工甲一", employee_no="R1"),
            bound_object=FileBoundObjectSummary(object_type="export_job", object_id=_SAMPLE_EXPORT_ID),
            created_at=_SAMPLE_CREATED_AT,
            purge_after=_SAMPLE_PURGE_AT,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)
_SAMPLE_SESSION_ID = UUID("00000000-0000-4000-8000-000000000702")
_SAMPLE_SHA256 = "a" * 64
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="分片上传会话不存在或无权访问", detail=None)
_PLAN_LIMIT_EXAMPLE = ErrorResponse(
    code=ErrorCode.PLAN_LIMIT_EXCEEDED,
    message="本租户存储空间已达到套餐上限，请清理历史文件或联系平台管理员升级套餐",
    detail={"quota": "storage"},
)
_STATE_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.MULTIPART_UPLOAD_STATE_CONFLICT,
    message="该分片上传会话已结束，无法继续操作",
    detail=None,
)
_INIT_MULTIPART_EXAMPLE = InitMultipartUploadResponse(
    session_id=_SAMPLE_SESSION_ID,
    category=MultipartUploadCategory.STAGED_UPLOAD,
    original_name="2026年度考核方案.pdf",
    extension="pdf",
    total_size_bytes=10 * 1024 * 1024,
    part_size_bytes=5 * 1024 * 1024,
    total_parts=2,
    status=MultipartUploadStatus.INITIATED,
    expires_at=_SAMPLE_PURGE_AT,
)
_UPLOAD_PART_EXAMPLE = UploadMultipartPartResponse(
    session_id=_SAMPLE_SESSION_ID,
    part_number=1,
    size_bytes=5 * 1024 * 1024,
    sha256=_SAMPLE_SHA256,
    uploaded_at=_SAMPLE_CREATED_AT,
)
_GET_MULTIPART_EXAMPLE = MultipartUploadSessionResponse(
    session_id=_SAMPLE_SESSION_ID,
    category=MultipartUploadCategory.STAGED_UPLOAD,
    original_name="2026年度考核方案.pdf",
    extension="pdf",
    declared_mime_type="application/pdf",
    total_size_bytes=10 * 1024 * 1024,
    part_size_bytes=5 * 1024 * 1024,
    total_parts=2,
    expected_sha256=None,
    status=MultipartUploadStatus.INITIATED,
    result_file_id=None,
    expires_at=_SAMPLE_PURGE_AT,
    created_at=_SAMPLE_CREATED_AT,
    uploaded_parts=[
        MultipartUploadedPartItem(
            part_number=1,
            size_bytes=5 * 1024 * 1024,
            sha256=_SAMPLE_SHA256,
            uploaded_at=_SAMPLE_CREATED_AT,
        )
    ],
)
_COMPLETE_MULTIPART_EXAMPLE = CompleteMultipartUploadResponse(
    session_id=_SAMPLE_SESSION_ID,
    file_id=_SAMPLE_FILE_ID,
    category=FileCategory.STAGED_UPLOAD,
    status=FileStatus.STAGED,
    original_name="2026年度考核方案.pdf",
    extension="pdf",
    mime_type="application/pdf",
    size_bytes=10 * 1024 * 1024,
    sha256=_SAMPLE_SHA256,
    created_at=_SAMPLE_CREATED_AT,
)
_ABORT_MULTIPART_EXAMPLE = AbortMultipartUploadResponse(
    session_id=_SAMPLE_SESSION_ID,
    status=MultipartUploadStatus.ABORTED,
    released_bytes=10 * 1024 * 1024,
)
_PART_BINARY_REQUEST_BODY: dict[str, object] = {
    "required": True,
    "content": {
        "application/octet-stream": {
            "schema": {"type": "string", "format": "binary", "description": "当前分片的原始二进制字节流"},
        }
    },
}


@router.get(
    "/usage",
    operation_id="getTenantStorageUsage",
    summary="查询本租户存储空间用量、套餐配额与按类别分布",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_READ),
    responses=contract_examples(
        _USAGE_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def get_tenant_storage_usage(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
) -> TenantStorageUsageResponse:
    platform_session, tenant_session = sessions
    return await service.get_tenant_storage_usage(ctx, tenant_session, platform_session)


@router.get(
    "",
    operation_id="listTenantFiles",
    summary="分页查询本租户文件元数据清单（只读，不提供下载入口）",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_READ),
    responses=contract_examples(
        _FILES_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def list_tenant_files(
    ctx: TenantContextDep,
    query: Annotated[ListTenantFilesQuery, Query()],
    tenant_session: TenantReadSession,
) -> TenantFileListResponse:
    return await service.list_tenant_files(ctx, tenant_session, query)


@router.post(
    "/multipart",
    status_code=status.HTTP_201_CREATED,
    operation_id="initMultipartUpload",
    summary="初始化大文件分片续传会话并原子预占租户存储配额",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_UPLOAD),
    responses=contract_examples(
        _INIT_MULTIPART_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PLAN_LIMIT_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def init_multipart_upload(
    ctx: TenantContextDep,
    payload: InitMultipartUploadRequest,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> InitMultipartUploadResponse:
    return await service.init_multipart_upload(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/multipart/{session_id}/parts/{part_number}",
    operation_id="uploadMultipartPart",
    summary="上传指定序号的二进制分片（支持幂等覆写重传）",
    openapi_extra={
        **route_policy(RouteCategory.TENANT, FILE_ITEM_UPLOAD),
        "requestBody": _PART_BINARY_REQUEST_BODY,
    },
    responses=contract_examples(
        _UPLOAD_PART_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def upload_multipart_part(
    request: Request,
    ctx: TenantContextDep,
    session_id: Annotated[UUID, Path(description="分片上传会话编号")],
    part_number: Annotated[int, Path(ge=1, description="分片序号（从 1 开始）")],
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> UploadMultipartPartResponse:
    return await service.upload_multipart_part(
        ctx,
        tenant_session,
        platform_session,
        session_id=session_id,
        part_number=part_number,
        body_stream=request.stream(),
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/multipart/{session_id}",
    operation_id="getMultipartUploadSession",
    summary="查询本人分片上传会话元数据与已上传分片清单（用于断点续传）",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_UPLOAD),
    responses=contract_examples(
        _GET_MULTIPART_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_multipart_upload_session(
    ctx: TenantContextDep,
    session_id: Annotated[UUID, Path(description="分片上传会话编号")],
    tenant_session: TenantReadSession,
) -> MultipartUploadSessionResponse:
    return await service.get_multipart_upload_session(ctx, tenant_session, session_id=session_id)


@router.post(
    "/multipart/{session_id}/complete",
    operation_id="completeMultipartUpload",
    summary="完成分片合并、整文件 SHA-256 校验与 12 类内容魔数嗅探并落盘为暂存文件",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_UPLOAD),
    responses=contract_examples(
        _COMPLETE_MULTIPART_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def complete_multipart_upload(
    ctx: TenantContextDep,
    session_id: Annotated[UUID, Path(description="分片上传会话编号")],
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> CompleteMultipartUploadResponse:
    return await service.complete_multipart_upload(
        ctx,
        tenant_session,
        platform_session,
        session_id=session_id,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.post(
    "/multipart/{session_id}/abort",
    operation_id="abortMultipartUpload",
    summary="取消进行中的分片上传会话、清理临时分片并释放预占存储配额",
    openapi_extra=route_policy(RouteCategory.TENANT, FILE_ITEM_UPLOAD),
    responses=contract_examples(
        _ABORT_MULTIPART_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def abort_multipart_upload(
    ctx: TenantContextDep,
    session_id: Annotated[UUID, Path(description="分片上传会话编号")],
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AbortMultipartUploadResponse:
    return await service.abort_multipart_upload(
        ctx,
        tenant_session,
        platform_session,
        session_id=session_id,
        storage_root=settings.file_storage_root,
        clock=clock,
    )
