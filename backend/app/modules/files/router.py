"""租户文件管理路由：只读存储用量与文件元数据清单（单一标签 files，不提供下载他人文件接口）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.guard import TenantContextDep
from app.auth.permissions import FILE_ITEM_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import TenantCrossDbReadSessions, TenantReadSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.files import service
from app.modules.files.schemas import (
    FileBoundObjectSummary,
    FileCategory,
    FileOwnerSummary,
    FileStatus,
    ListTenantFilesQuery,
    StorageCategoryUsageItem,
    TenantFileListItem,
    TenantFileListResponse,
    TenantStorageUsageResponse,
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
