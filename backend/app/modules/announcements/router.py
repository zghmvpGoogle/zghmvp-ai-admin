"""公告管理、素材上传下载与收件人阅读确认路由（单一标签 announcements，44 个接口，#114–#117）。"""

from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import (
    ANNOUNCEMENT_DRAFT_EDIT,
    ANNOUNCEMENT_ITEM_EXPORT,
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_READ,
    ANNOUNCEMENT_ITEM_REVOKE,
    PLATFORM_ANNOUNCEMENT_EDIT,
    PLATFORM_ANNOUNCEMENT_EXPORT,
    PLATFORM_ANNOUNCEMENT_PUBLISH,
    PLATFORM_ANNOUNCEMENT_READ,
    PLATFORM_ANNOUNCEMENT_REVOKE,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import (
    PlatformSessionDep,
    TenantCrossDbReadSessions,
    TenantReadSession,
    TenantWriteSession,
    get_settings,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.core.settings import Settings
from app.modules.announcements import service
from app.modules.announcements.schemas import (
    AcknowledgeAnnouncementResponse,
    AnnouncementDeleteResponse,
    AnnouncementDetailResponse,
    AnnouncementListItem,
    AnnouncementListResponse,
    AnnouncementRecipientItem,
    AnnouncementRecipientListResponse,
    AnnouncementSource,
    AnnouncementStatus,
    AnnouncementTargetOptionsResponse,
    AnnouncementTargetOptionType,
    AnnouncementVersionDetail,
    AnnouncementVersionStatsResponse,
    AnnouncementVersionStatus,
    AnnouncementVersionSummary,
    CreateAnnouncementDraftRequest,
    CreatePlatformAnnouncementDraftRequest,
    DismissAnnouncementBannerResponse,
    DraftPatch,
    EstimateAnnouncementRecipientsRequest,
    EstimatePlatformAnnouncementRecipientsRequest,
    EstimateRecipientsResponse,
    MyAnnouncementDetailResponse,
    MyAnnouncementItem,
    MyAnnouncementListResponse,
    NotificationLevel,
    PendingAnnouncementsResponse,
    PlatformDraftPatch,
    PublishAnnouncementRequest,
    PublishAnnouncementResponse,
    RecipientReadStatusFilter,
    RecordAnnouncementViewResponse,
    RemindAnnouncementResponse,
    RevokeAnnouncementRequest,
    RevokeAnnouncementResponse,
    TargetOptionItem,
    UpdateAnnouncementCollaboratorsRequest,
    UpdateAnnouncementCollaboratorsResponse,
    UpdateAnnouncementDraftRequest,
    UpdatePlatformAnnouncementDraftRequest,
    UploadedAnnouncementAssetResponse,
    default_empty_tiptap_doc,
)

router = APIRouter(tags=["announcements"])

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_SAMPLE_XLSX_B64 = "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA=="
_SAMPLE_BINARY_B64 = "iVBORw0KGgo="

_SAMPLE_ANN_ID = UUID("00000000-0000-4000-8000-000000000801")
_SAMPLE_VER_ID = UUID("00000000-0000-4000-8000-000000000802")
_SAMPLE_FILE_ID = UUID("00000000-0000-4000-8000-000000000803")
_SAMPLE_OWNER_ID = UUID("00000000-0000-4000-8000-000000000804")
_SAMPLE_TIME = datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC)

_AUTH_REQUIRED_ERR = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERMISSION_DENIED_ERR = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_NOT_FOUND_ERR = ErrorResponse(code=ErrorCode.NOT_FOUND, message="公告不存在", detail=None)
_VERSION_CONFLICT_ERR = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="公告草稿已被他人更新，请重新加载后再保存",
    detail={"current_version": 2},
)
_STATE_CONFLICT_ERR = ErrorResponse(
    code=ErrorCode.ANNOUNCEMENT_STATE_CONFLICT,
    message="当前公告状态不允许执行该操作",
    detail={"status": "revoked", "reason": "already_revoked"},
)
_MIN_READ_ERR = ErrorResponse(
    code=ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET,
    message="请至少阅读满 5 秒后再确认（剩余 3 秒）",
    detail={"reason": "too_early", "ack_available_at": "2026-12-06T08:00:05+00:00", "remaining_seconds": 3},
)
_ACK_REQUIRED_ERR = ErrorResponse(
    code=ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
    message="您有必须阅读并确认的紧急公告，请确认后再继续操作",
    detail={"pending_count": 1},
)
_RATE_LIMITED_ERR = ErrorResponse(
    code=ErrorCode.RATE_LIMITED,
    message="同一版本两次提醒间隔不得少于 60 分钟，请稍后再试",
    detail={"retry_after_seconds": 1800},
)
_EXPORT_LIMIT_ERR = ErrorResponse(
    code=ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
    message="阅读名单导出行数超过上限，请缩小筛选范围",
    detail={"row_count": 50001, "max_rows": 50000},
)
_VALIDATION_ERR = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="请求参数校验失败",
    detail={"fields": [{"loc": ["body", "title"], "code": "title_required", "message": "发布公告前必须填写标题"}]},
)

_UPLOAD_EXAMPLE = UploadedAnnouncementAssetResponse(
    file_id=_SAMPLE_FILE_ID,
    original_name="cover.png",
    extension="png",
    mime_type="image/png",
    size_bytes=12800,
    purpose="inline_image",
)

_VER_SUMMARY_EXAMPLE = AnnouncementVersionSummary(
    version_id=_SAMPLE_VER_ID,
    version_no=1,
    title="系统维护通知",
    level=NotificationLevel.IMPORTANT,
    enforced=False,
    min_read_seconds=0,
    status=AnnouncementVersionStatus.ACTIVE,
    recipient_count=25,
    scheduled_at=None,
    expires_at=None,
    publish_requested_at=_SAMPLE_TIME,
    activated_at=_SAMPLE_TIME,
    superseded_at=None,
    revoked_at=None,
)

_DETAIL_EXAMPLE = AnnouncementDetailResponse(
    id=_SAMPLE_ANN_ID,
    status=AnnouncementStatus.DRAFT,
    version=1,
    title="系统维护通知",
    summary="本周日晚间例行维护",
    content=default_empty_tiptap_doc(),
    level=NotificationLevel.IMPORTANT,
    enforced=False,
    min_read_seconds=0,
    targets={"all": True, "departments": [], "roles": [], "groups": [], "employees": []},
    scheduled_at=None,
    expires_at=None,
    pinned=False,
    current_version_no=0,
    owner_id=_SAMPLE_OWNER_ID,
    owner_name="管理员",
    can_edit=True,
    can_manage_collaborators=True,
    revoked_at=None,
    revoke_reason=None,
    created_at=_SAMPLE_TIME,
    updated_at=_SAMPLE_TIME,
    versions=[],
    collaborators=[],
)

_LIST_EXAMPLE = AnnouncementListResponse(
    items=[
        AnnouncementListItem(
            id=_SAMPLE_ANN_ID,
            status=AnnouncementStatus.PUBLISHED,
            version=2,
            title="系统维护通知",
            summary="本周日晚间例行维护",
            level=NotificationLevel.IMPORTANT,
            enforced=False,
            min_read_seconds=0,
            pinned=False,
            current_version_no=1,
            current_version_id=_SAMPLE_VER_ID,
            current_version_status=AnnouncementVersionStatus.ACTIVE,
            recipient_count=25,
            viewed_count=18,
            acknowledged_count=0,
            scheduled_at=None,
            activated_at=_SAMPLE_TIME,
            expires_at=None,
            owner_name="管理员",
            updated_at=_SAMPLE_TIME,
            created_at=_SAMPLE_TIME,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)

_VER_DETAIL_EXAMPLE = AnnouncementVersionDetail(
    **_VER_SUMMARY_EXAMPLE.model_dump(),
    announcement_id=_SAMPLE_ANN_ID,
    summary="本周日晚间例行维护",
    content=default_empty_tiptap_doc(),
    targets={"all": True},
    pinned=False,
    file_ids=[],
)

_MY_ITEM_EXAMPLE = MyAnnouncementItem(
    source="tenant",
    announcement_id=_SAMPLE_ANN_ID,
    version_id=_SAMPLE_VER_ID,
    version_no=1,
    title="紧急安全公告",
    summary="请务必在 5 秒阅读后点击确认",
    level=NotificationLevel.URGENT,
    enforced=True,
    min_read_seconds=5,
    pinned=True,
    status=AnnouncementVersionStatus.ACTIVE,
    activated_at=_SAMPLE_TIME,
    expires_at=None,
    first_viewed_at=None,
    acknowledged_at=None,
    dismissed_at=None,
    ack_available_at=None,
)

_MULTIPART_REQUEST_BODY: dict[str, Any] = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {
                "type": "object",
                "required": ["file", "purpose"],
                "properties": {
                    "file": {"type": "string", "format": "binary", "description": "待上传的单个图片或附件"},
                    "purpose": {
                        "type": "string",
                        "enum": ["inline_image", "attachment"],
                        "description": "上传用途：inline_image 或 attachment",
                    },
                },
            }
        }
    },
}


def _binary_download_responses(
    description: str, media_type: str = "application/octet-stream"
) -> dict[int | str, dict[str, Any]]:
    return {
        200: {
            "description": description,
            "content": {
                media_type: {
                    "schema": {"type": "string", "format": "binary"},
                    "example": _SAMPLE_XLSX_B64 if media_type == _XLSX_MEDIA_TYPE else _SAMPLE_BINARY_B64,
                }
            },
        },
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_ERR.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_ERR.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _NOT_FOUND_ERR.model_dump(mode="json")}},
        },
    }


SettingsDep = Annotated[Settings, Depends(get_settings)]


# ===========================================================================
# 一、租户公告素材上传与预览下载（#115 S5B-P1b，静态前缀在 /{announcement_id} 之前）
# ===========================================================================


@router.post(
    "/tenant/announcements/assets",
    operation_id="uploadAnnouncementAsset",
    summary="上传租户公告图片或附件至暂存区（multipart/form-data，单次限 1 个文件）",
    response_model=UploadedAnnouncementAssetResponse,
    openapi_extra={
        **route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
        "requestBody": _MULTIPART_REQUEST_BODY,
    },
    responses=contract_examples(
        _UPLOAD_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 422: _VALIDATION_ERR},
    ),
)
async def upload_announcement_asset(
    request: Request,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> UploadedAnnouncementAssetResponse:
    return await service.upload_announcement_asset(
        ctx,
        tenant_session,
        platform_session,
        request=request,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/tenant/announcements/assets/{file_id}",
    operation_id="downloadAnnouncementStagedAsset",
    summary="预览或下载本人上传的租户暂存公告素材",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=_binary_download_responses("暂存公告素材文件流"),
)
async def download_announcement_staged_asset(
    file_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    settings: SettingsDep,
) -> Response:
    return await service.download_announcement_staged_asset(
        ctx,
        tenant_session,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


# ===========================================================================
# 二、租户公告管理（17 个接口，#116 S5B-P2）
# ===========================================================================


@router.get(
    "/tenant/announcements/target-options",
    operation_id="listAnnouncementTargetOptions",
    summary="按类型与关键词检索租户公告发送目标可选项（仅编号与名称）",
    response_model=AnnouncementTargetOptionsResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        AnnouncementTargetOptionsResponse(items=[TargetOptionItem(id=_SAMPLE_OWNER_ID, name="研发部")]),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR},
    ),
)
async def list_announcement_target_options(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    target_type: Annotated[AnnouncementTargetOptionType, Query(alias="type", description="目标类型")],
    keyword: Annotated[str | None, Query(max_length=100, description="名称或编码关键词")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="最大返回条数")] = 50,
) -> AnnouncementTargetOptionsResponse:
    platform_session, tenant_session = sessions
    return await service.list_announcement_target_options(
        ctx,
        tenant_session,
        platform_session,
        target_type=target_type,
        keyword=keyword,
        limit=limit,
    )


@router.get(
    "/tenant/announcements",
    operation_id="listAnnouncements",
    summary="分页查询当前成员有权查看的租户公告列表",
    response_model=AnnouncementListResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=contract_examples(
        _LIST_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR},
    ),
)
async def list_announcements(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    status: Annotated[AnnouncementStatus | None, Query(description="按状态筛选")] = None,
    level: Annotated[NotificationLevel | None, Query(description="按提醒级别筛选")] = None,
    keyword: Annotated[str | None, Query(max_length=120, description="按标题关键词搜索")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> AnnouncementListResponse:
    return await service.list_announcements(
        ctx,
        tenant_session,
        status=status,
        level=level,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/tenant/announcements",
    operation_id="createAnnouncementDraft",
    summary="新建租户公告草稿",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_announcement_draft(
    payload: CreateAnnouncementDraftRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    return await service.create_draft(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/tenant/announcements/{announcement_id}",
    operation_id="getAnnouncement",
    summary="获取租户公告详情（草稿工作区、历史版本与协作者）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_announcement(
    announcement_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AnnouncementDetailResponse:
    return await service.get_announcement(ctx, tenant_session, announcement_id)


@router.get(
    "/tenant/announcements/{announcement_id}/versions/{version_id}",
    operation_id="getAnnouncementVersion",
    summary="获取租户公告指定历史版本的不可变快照详情",
    response_model=AnnouncementVersionDetail,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=contract_examples(
        _VER_DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_announcement_version(
    announcement_id: UUID,
    version_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AnnouncementVersionDetail:
    return await service.get_announcement_version(ctx, tenant_session, announcement_id, version_id)


@router.patch(
    "/tenant/announcements/{announcement_id}/draft",
    operation_id="updateAnnouncementDraft",
    summary="保存租户公告草稿（乐观锁 expected_version + Tiptap 白名单净化）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _VERSION_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def update_announcement_draft(
    announcement_id: UUID,
    payload: UpdateAnnouncementDraftRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    patch_data = payload.model_dump(exclude={"expected_version"}, exclude_unset=True)
    patch = DraftPatch.model_validate(patch_data)
    return await service.save_draft(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        expected_version=payload.expected_version,
        patch=patch,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.delete(
    "/tenant/announcements/{announcement_id}",
    operation_id="deleteAnnouncementDraft",
    summary="删除租户公告草稿（仅草稿状态允许删除）",
    response_model=AnnouncementDeleteResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        AnnouncementDeleteResponse(deleted_id=_SAMPLE_ANN_ID),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR, 409: _STATE_CONFLICT_ERR},
    ),
)
async def delete_announcement_draft(
    announcement_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> AnnouncementDeleteResponse:
    return await service.delete_draft(ctx, tenant_session, platform_session, announcement_id, clock=clock)


@router.get(
    "/tenant/announcements/{announcement_id}/assets/{file_id}",
    operation_id="downloadAnnouncementAsset",
    summary="下载租户公告已绑定图片或附件（管理端预览）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=_binary_download_responses("公告已绑定素材文件流"),
)
async def download_announcement_asset(
    announcement_id: UUID,
    file_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    settings: SettingsDep,
) -> Response:
    return await service.download_announcement_asset(
        ctx,
        tenant_session,
        announcement_id=announcement_id,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.put(
    "/tenant/announcements/{announcement_id}/collaborators",
    operation_id="updateAnnouncementCollaborators",
    summary="更新租户公告协作者授权列表（仅所有者或全量管理权限）",
    response_model=UpdateAnnouncementCollaboratorsResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        UpdateAnnouncementCollaboratorsResponse(announcement_id=_SAMPLE_ANN_ID, collaborators=[]),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR, 422: _VALIDATION_ERR},
    ),
)
async def update_announcement_collaborators(
    announcement_id: UUID,
    payload: UpdateAnnouncementCollaboratorsRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> UpdateAnnouncementCollaboratorsResponse:
    return await service.update_announcement_collaborators(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/recipient-estimate",
    operation_id="estimateAnnouncementRecipients",
    summary="估算租户公告预计收件人数（与平台库有效成员求交去重）",
    response_model=EstimateRecipientsResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_PUBLISH),
    responses=contract_examples(
        EstimateRecipientsResponse(estimated_count=42),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def estimate_announcement_recipients(
    announcement_id: UUID,
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
    payload: EstimateAnnouncementRecipientsRequest | None = None,
) -> EstimateRecipientsResponse:
    platform_session, tenant_session = sessions
    return await service.estimate_announcement_recipients(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/publish",
    operation_id="publishAnnouncement",
    summary="发布租户公告或发布修订版（发件箱投递收件快照任务）",
    response_model=PublishAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_PUBLISH),
    responses=contract_examples(
        PublishAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            version_no=1,
            status=AnnouncementVersionStatus.PUBLISHING,
            scheduled_at=None,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def publish_announcement(
    announcement_id: UUID,
    payload: PublishAnnouncementRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> PublishAnnouncementResponse:
    return await service.publish_announcement(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/revoke",
    operation_id="revokeAnnouncement",
    summary="撤回已发布或已排期的租户公告（原因必填，保留既有确认记录）",
    response_model=RevokeAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_REVOKE),
    responses=contract_examples(
        RevokeAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            status=AnnouncementStatus.REVOKED,
            revoked_at=_SAMPLE_TIME,
            revoke_reason="内容需修正",
            revoked_version_count=1,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def revoke_announcement(
    announcement_id: UUID,
    payload: RevokeAnnouncementRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> RevokeAnnouncementResponse:
    return await service.revoke_announcement(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/copy",
    operation_id="copyAnnouncement",
    summary="复制租户公告为新草稿（独立复制关联图片与附件）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_DRAFT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def copy_announcement(
    announcement_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    return await service.copy_announcement(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/tenant/announcements/{announcement_id}/versions/{version_id}/stats",
    operation_id="getAnnouncementVersionStats",
    summary="获取租户公告指定版本的阅读与确认统计汇总",
    response_model=AnnouncementVersionStatsResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=contract_examples(
        AnnouncementVersionStatsResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            version_no=1,
            status=AnnouncementVersionStatus.ACTIVE,
            level=NotificationLevel.URGENT,
            enforced=True,
            total_recipients=20,
            viewed_count=15,
            unviewed_count=5,
            acknowledged_count=12,
            unacknowledged_count=8,
            dismissed_count=0,
            view_rate=0.75,
            ack_rate=0.6,
            last_reminded_at=None,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_announcement_version_stats(
    announcement_id: UUID,
    version_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> AnnouncementVersionStatsResponse:
    return await service.get_announcement_version_stats(ctx, tenant_session, announcement_id, version_id)


@router.get(
    "/tenant/announcements/{announcement_id}/versions/{version_id}/recipients",
    operation_id="listAnnouncementVersionRecipients",
    summary="分页查询租户公告指定版本的收件人阅读与确认名单",
    response_model=AnnouncementRecipientListResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_READ),
    responses=contract_examples(
        AnnouncementRecipientListResponse(
            items=[
                AnnouncementRecipientItem(
                    recipient_id=_SAMPLE_OWNER_ID,
                    display_name="张三",
                    employee_no="E001",
                    department_name="研发部",
                    first_viewed_at=_SAMPLE_TIME,
                    acknowledged_at=_SAMPLE_TIME,
                    dismissed_at=None,
                    remind_count=0,
                    last_reminded_at=None,
                )
            ],
            total=1,
            page=1,
            page_size=20,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def list_announcement_version_recipients(
    announcement_id: UUID,
    version_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    status: Annotated[RecipientReadStatusFilter, Query(description="阅读状态筛选")] = RecipientReadStatusFilter.ALL,
    department_id: Annotated[UUID | None, Query(description="按部门（含下级）筛选")] = None,
    keyword: Annotated[str | None, Query(max_length=100, description="姓名或工号关键词")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> AnnouncementRecipientListResponse:
    return await service.list_announcement_version_recipients(
        ctx,
        tenant_session,
        announcement_id,
        version_id,
        status_filter=status,
        department_id=department_id,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/versions/{version_id}/recipients/exports",
    operation_id="exportAnnouncementVersionRecipients",
    summary="导出租户公告版本阅读名单（带水印 .xlsx，先提交数据访问审计再返回）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_EXPORT),
    responses={
        **_binary_download_responses("带水印的阅读名单 .xlsx 文件流", media_type=_XLSX_MEDIA_TYPE),
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_LIMIT_ERR.model_dump(mode="json")}},
        },
    },
)
async def export_announcement_version_recipients(
    announcement_id: UUID,
    version_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
    status: Annotated[RecipientReadStatusFilter, Query(description="阅读状态筛选")] = RecipientReadStatusFilter.ALL,
    department_id: Annotated[UUID | None, Query(description="按部门（含下级）筛选")] = None,
    keyword: Annotated[str | None, Query(max_length=100, description="姓名或工号关键词")] = None,
) -> Response:
    return await service.export_announcement_version_recipients(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        version_id,
        status_filter=status,
        department_id=department_id,
        keyword=keyword,
        clock=clock,
    )


@router.post(
    "/tenant/announcements/{announcement_id}/versions/{version_id}/remind",
    operation_id="remindAnnouncementUnviewed",
    summary="再次提醒租户公告当前生效版本的未查看收件人（受冷却间隔限流）",
    response_model=RemindAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, ANNOUNCEMENT_ITEM_PUBLISH),
    responses=contract_examples(
        RemindAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            reminded_count=5,
            reminded_at=_SAMPLE_TIME,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            429: _RATE_LIMITED_ERR,
        },
    ),
)
async def remind_announcement_unviewed(
    announcement_id: UUID,
    version_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> RemindAnnouncementResponse:
    return await service.remind_announcement_unviewed(
        ctx,
        tenant_session,
        platform_session,
        announcement_id,
        version_id,
        clock=clock,
    )


# ===========================================================================
# 三、平台公告素材上传下载与管理（2 + 16 = 18 个接口，#115 / #116）
# ===========================================================================


@router.post(
    "/platform/announcements/assets",
    operation_id="uploadPlatformAnnouncementAsset",
    summary="上传平台公告图片或附件至平台暂存区（不扣租户配额）",
    response_model=UploadedAnnouncementAssetResponse,
    openapi_extra={
        **route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
        "requestBody": _MULTIPART_REQUEST_BODY,
    },
    responses=contract_examples(
        _UPLOAD_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 422: _VALIDATION_ERR},
    ),
)
async def upload_platform_announcement_asset(
    request: Request,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> UploadedAnnouncementAssetResponse:
    return await service.upload_platform_announcement_asset(
        auth_session,
        platform_session,
        request=request,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/platform/announcements/assets/{file_id}",
    operation_id="downloadPlatformAnnouncementStagedAsset",
    summary="预览或下载本人上传的平台暂存公告素材",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=_binary_download_responses("平台暂存公告素材文件流"),
)
async def download_platform_announcement_staged_asset(
    file_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
) -> Response:
    return await service.download_platform_announcement_staged_asset(
        auth_session,
        platform_session,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.get(
    "/platform/announcements/target-options",
    operation_id="listPlatformAnnouncementTargetOptions",
    summary="按关键词检索平台公告目标可选就绪租户（编号、名称与编码）",
    response_model=AnnouncementTargetOptionsResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=contract_examples(
        AnnouncementTargetOptionsResponse(
            items=[TargetOptionItem(id=_SAMPLE_OWNER_ID, name="示例企业", subtitle="acme")]
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR},
    ),
)
async def list_platform_announcement_target_options(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    keyword: Annotated[str | None, Query(max_length=100, description="租户名称或编码关键词")] = None,
    limit: Annotated[int, Query(ge=1, le=100, description="最大返回条数")] = 50,
) -> AnnouncementTargetOptionsResponse:
    return await service.list_platform_announcement_target_options(
        platform_session,
        keyword=keyword,
        limit=limit,
    )


@router.get(
    "/platform/announcements",
    operation_id="listPlatformAnnouncements",
    summary="分页查询平台公告列表",
    response_model=AnnouncementListResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=contract_examples(
        _LIST_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR},
    ),
)
async def list_platform_announcements(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    status: Annotated[AnnouncementStatus | None, Query(description="按状态筛选")] = None,
    level: Annotated[NotificationLevel | None, Query(description="按提醒级别筛选")] = None,
    keyword: Annotated[str | None, Query(max_length=120, description="按标题关键词搜索")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> AnnouncementListResponse:
    return await service.list_platform_announcements(
        platform_session,
        status=status,
        level=level,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/platform/announcements",
    operation_id="createPlatformAnnouncementDraft",
    summary="新建平台公告草稿",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_platform_announcement_draft(
    payload: CreatePlatformAnnouncementDraftRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    return await service.create_platform_draft(
        auth_session,
        platform_session,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/platform/announcements/{announcement_id}",
    operation_id="getPlatformAnnouncement",
    summary="获取平台公告详情（草稿工作区与历史版本）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_platform_announcement(
    announcement_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> AnnouncementDetailResponse:
    return await service.get_platform_announcement(platform_session, announcement_id)


@router.get(
    "/platform/announcements/{announcement_id}/versions/{version_id}",
    operation_id="getPlatformAnnouncementVersion",
    summary="获取平台公告指定历史版本快照详情",
    response_model=AnnouncementVersionDetail,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=contract_examples(
        _VER_DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_platform_announcement_version(
    announcement_id: UUID,
    version_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> AnnouncementVersionDetail:
    return await service.get_platform_announcement_version(platform_session, announcement_id, version_id)


@router.patch(
    "/platform/announcements/{announcement_id}/draft",
    operation_id="updatePlatformAnnouncementDraft",
    summary="保存平台公告草稿（乐观锁 expected_version + Tiptap 白名单净化）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _VERSION_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def update_platform_announcement_draft(
    announcement_id: UUID,
    payload: UpdatePlatformAnnouncementDraftRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    patch_data = payload.model_dump(exclude={"expected_version"}, exclude_unset=True)
    patch = PlatformDraftPatch.model_validate(patch_data)
    return await service.save_platform_draft(
        auth_session,
        platform_session,
        announcement_id,
        expected_version=payload.expected_version,
        patch=patch,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.delete(
    "/platform/announcements/{announcement_id}",
    operation_id="deletePlatformAnnouncementDraft",
    summary="删除平台公告草稿（仅草稿状态允许删除）",
    response_model=AnnouncementDeleteResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=contract_examples(
        AnnouncementDeleteResponse(deleted_id=_SAMPLE_ANN_ID),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR, 409: _STATE_CONFLICT_ERR},
    ),
)
async def delete_platform_announcement_draft(
    announcement_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AnnouncementDeleteResponse:
    return await service.delete_platform_draft(auth_session, platform_session, announcement_id, clock=clock)


@router.get(
    "/platform/announcements/{announcement_id}/assets/{file_id}",
    operation_id="downloadPlatformAnnouncementAsset",
    summary="下载平台公告已绑定图片或附件（管理端预览）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=_binary_download_responses("平台公告已绑定素材文件流"),
)
async def download_platform_announcement_asset(
    announcement_id: UUID,
    file_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
) -> Response:
    return await service.download_platform_announcement_asset(
        platform_session,
        announcement_id=announcement_id,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
    )


@router.post(
    "/platform/announcements/{announcement_id}/recipient-estimate",
    operation_id="estimatePlatformAnnouncementRecipients",
    summary="估算平台公告预计收件账号数与目标就绪租户数",
    response_model=EstimateRecipientsResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_PUBLISH),
    responses=contract_examples(
        EstimateRecipientsResponse(estimated_count=128, target_tenant_count=3),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def estimate_platform_announcement_recipients(
    announcement_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    payload: EstimatePlatformAnnouncementRecipientsRequest | None = None,
) -> EstimateRecipientsResponse:
    return await service.estimate_platform_announcement_recipients(
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/platform/announcements/{announcement_id}/publish",
    operation_id="publishPlatformAnnouncement",
    summary="发布平台公告或发布修订版（同事务投递平台收件快照任务）",
    response_model=PublishAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_PUBLISH),
    responses=contract_examples(
        PublishAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            version_no=1,
            status=AnnouncementVersionStatus.PUBLISHING,
            scheduled_at=None,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def publish_platform_announcement(
    announcement_id: UUID,
    payload: PublishAnnouncementRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PublishAnnouncementResponse:
    return await service.publish_platform_announcement(
        auth_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/platform/announcements/{announcement_id}/revoke",
    operation_id="revokePlatformAnnouncement",
    summary="撤回已发布或已排期的平台公告（原因必填，保留既有确认记录）",
    response_model=RevokeAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_REVOKE),
    responses=contract_examples(
        RevokeAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            status=AnnouncementStatus.REVOKED,
            revoked_at=_SAMPLE_TIME,
            revoke_reason="内容需修正",
            revoked_version_count=1,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def revoke_platform_announcement(
    announcement_id: UUID,
    payload: RevokeAnnouncementRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> RevokeAnnouncementResponse:
    return await service.revoke_platform_announcement(
        auth_session,
        platform_session,
        announcement_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/platform/announcements/{announcement_id}/copy",
    operation_id="copyPlatformAnnouncement",
    summary="复制平台公告为新草稿（独立复制平台命名空间关联素材）",
    response_model=AnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EDIT),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def copy_platform_announcement(
    announcement_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> AnnouncementDetailResponse:
    return await service.copy_platform_announcement(
        auth_session,
        platform_session,
        announcement_id,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.get(
    "/platform/announcements/{announcement_id}/versions/{version_id}/stats",
    operation_id="getPlatformAnnouncementVersionStats",
    summary="获取平台公告指定版本的阅读与确认统计汇总",
    response_model=AnnouncementVersionStatsResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=contract_examples(
        AnnouncementVersionStatsResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            version_no=1,
            status=AnnouncementVersionStatus.ACTIVE,
            level=NotificationLevel.URGENT,
            enforced=True,
            total_recipients=50,
            viewed_count=40,
            unviewed_count=10,
            acknowledged_count=35,
            unacknowledged_count=15,
            dismissed_count=0,
            view_rate=0.8,
            ack_rate=0.7,
            last_reminded_at=None,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_platform_announcement_version_stats(
    announcement_id: UUID,
    version_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
) -> AnnouncementVersionStatsResponse:
    return await service.get_platform_announcement_version_stats(platform_session, announcement_id, version_id)


@router.get(
    "/platform/announcements/{announcement_id}/versions/{version_id}/recipients",
    operation_id="listPlatformAnnouncementVersionRecipients",
    summary="分页查询平台公告指定版本的收件账号阅读与确认名单",
    response_model=AnnouncementRecipientListResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_READ),
    responses=contract_examples(
        AnnouncementRecipientListResponse(
            items=[
                AnnouncementRecipientItem(
                    recipient_id=_SAMPLE_OWNER_ID,
                    display_name="李四",
                    username="lisi",
                    first_viewed_at=_SAMPLE_TIME,
                    acknowledged_at=_SAMPLE_TIME,
                    dismissed_at=None,
                    remind_count=0,
                    last_reminded_at=None,
                )
            ],
            total=1,
            page=1,
            page_size=20,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def list_platform_announcement_version_recipients(
    announcement_id: UUID,
    version_id: UUID,
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    status: Annotated[RecipientReadStatusFilter, Query(description="阅读状态筛选")] = RecipientReadStatusFilter.ALL,
    keyword: Annotated[str | None, Query(max_length=100, description="姓名或用户名关键词")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> AnnouncementRecipientListResponse:
    return await service.list_platform_announcement_version_recipients(
        platform_session,
        announcement_id,
        version_id,
        status_filter=status,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/platform/announcements/{announcement_id}/versions/{version_id}/recipients/exports",
    operation_id="exportPlatformAnnouncementVersionRecipients",
    summary="导出平台公告版本阅读名单（带水印 .xlsx，先提交平台审计再返回）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_EXPORT),
    responses={
        **_binary_download_responses("带水印的平台公告阅读名单 .xlsx 文件流", media_type=_XLSX_MEDIA_TYPE),
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_LIMIT_ERR.model_dump(mode="json")}},
        },
    },
)
async def export_platform_announcement_version_recipients(
    announcement_id: UUID,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    status: Annotated[RecipientReadStatusFilter, Query(description="阅读状态筛选")] = RecipientReadStatusFilter.ALL,
    keyword: Annotated[str | None, Query(max_length=100, description="姓名或用户名关键词")] = None,
) -> Response:
    return await service.export_platform_announcement_version_recipients(
        auth_session,
        platform_session,
        announcement_id,
        version_id,
        status_filter=status,
        keyword=keyword,
        clock=clock,
    )


@router.post(
    "/platform/announcements/{announcement_id}/versions/{version_id}/remind",
    operation_id="remindPlatformAnnouncementUnviewed",
    summary="再次提醒平台公告当前生效版本的未查看收件账号（受冷却间隔限流）",
    response_model=RemindAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ANNOUNCEMENT_PUBLISH),
    responses=contract_examples(
        RemindAnnouncementResponse(
            announcement_id=_SAMPLE_ANN_ID,
            version_id=_SAMPLE_VER_ID,
            reminded_count=10,
            reminded_at=_SAMPLE_TIME,
        ),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _PERMISSION_DENIED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
            429: _RATE_LIMITED_ERR,
        },
    ),
)
async def remind_platform_announcement_unviewed(
    announcement_id: UUID,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> RemindAnnouncementResponse:
    return await service.remind_platform_announcement_unviewed(
        auth_session,
        platform_session,
        announcement_id,
        version_id,
        clock=clock,
    )


# ===========================================================================
# 四、收件人侧 7 个限用途接口（仅租户工作会话，#117 S5B-P3）
# ===========================================================================


@router.get(
    "/me/announcements/pending",
    operation_id="listPendingAnnouncements",
    summary="查询当前租户工作会话下待处理的生效中公告（强制模式白名单）",
    response_model=PendingAnnouncementsResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        PendingAnnouncementsResponse(
            server_now=_SAMPLE_TIME,
            urgent_pending=[],
            important_unread=[],
            active_banners=[],
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR},
    ),
)
async def list_pending_announcements(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PendingAnnouncementsResponse:
    return await service.list_pending_announcements(
        platform_session,
        auth_session=auth_session,
        clock=clock,
    )


@router.get(
    "/me/announcements",
    operation_id="listMyAnnouncements",
    summary="分页查询本人收到的租户与平台公告（含历史版本只读记录）",
    response_model=MyAnnouncementListResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        MyAnnouncementListResponse(items=[_MY_ITEM_EXAMPLE], total=1, page=1, page_size=20),
        errors={401: _AUTH_REQUIRED_ERR, 403: _ACK_REQUIRED_ERR},
    ),
)
async def list_my_announcements(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    unviewed_only: Annotated[bool, Query(description="是否仅看未查看公告")] = False,
    level: Annotated[NotificationLevel | None, Query(description="按提醒级别筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="每页条数")] = 20,
) -> MyAnnouncementListResponse:
    return await service.list_my_announcements(
        platform_session,
        auth_session=auth_session,
        unviewed_only=unviewed_only,
        level=level,
        page=page,
        page_size=page_size,
        clock=clock,
    )


@router.get(
    "/me/announcements/{source}/{version_id}",
    operation_id="getMyAnnouncement",
    summary="查看单条本人收件公告详情（强制模式白名单）",
    response_model=MyAnnouncementDetailResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        MyAnnouncementDetailResponse(
            **_MY_ITEM_EXAMPLE.model_dump(),
            content=default_empty_tiptap_doc(),
            server_now=_SAMPLE_TIME,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_my_announcement(
    source: AnnouncementSource,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> MyAnnouncementDetailResponse:
    return await service.get_my_announcement(
        platform_session,
        auth_session=auth_session,
        source=source,
        version_id=version_id,
        clock=clock,
    )


@router.get(
    "/me/announcements/{source}/{version_id}/assets/{file_id}",
    operation_id="downloadMyAnnouncementAsset",
    summary="下载本人收件公告版本引用的图片或附件（强制模式白名单）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=_binary_download_responses("收件公告素材文件流"),
)
async def download_my_announcement_asset(
    source: AnnouncementSource,
    version_id: UUID,
    file_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    return await service.download_my_announcement_asset(
        platform_session,
        auth_session=auth_session,
        source=source,
        version_id=version_id,
        file_id=file_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
        clock=clock,
    )


@router.post(
    "/me/announcements/{source}/{version_id}/view",
    operation_id="recordMyAnnouncementView",
    summary="记录本人首次查看公告的服务端时间（幂等，强制模式白名单）",
    response_model=RecordAnnouncementViewResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        RecordAnnouncementViewResponse(
            version_id=_SAMPLE_VER_ID,
            first_viewed_at=_SAMPLE_TIME,
            ack_available_at=_SAMPLE_TIME,
            server_now=_SAMPLE_TIME,
        ),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def record_my_announcement_view(
    source: AnnouncementSource,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> RecordAnnouncementViewResponse:
    return await service.record_my_announcement_view(
        platform_session,
        auth_session=auth_session,
        source=source,
        version_id=version_id,
        clock=clock,
    )


@router.post(
    "/me/announcements/{source}/{version_id}/ack",
    operation_id="acknowledgeMyAnnouncement",
    summary="确认已读紧急公告（服务端最短阅读校验 + 跨端实时同步，强制模式白名单）",
    response_model=AcknowledgeAnnouncementResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        AcknowledgeAnnouncementResponse(version_id=_SAMPLE_VER_ID, acknowledged_at=_SAMPLE_TIME),
        errors={401: _AUTH_REQUIRED_ERR, 403: _PERMISSION_DENIED_ERR, 404: _NOT_FOUND_ERR, 409: _MIN_READ_ERR},
    ),
)
async def acknowledge_my_announcement(
    source: AnnouncementSource,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AcknowledgeAnnouncementResponse:
    return await service.acknowledge_my_announcement(
        platform_session,
        auth_session=auth_session,
        source=source,
        version_id=version_id,
        clock=clock,
    )


@router.post(
    "/me/announcements/{source}/{version_id}/dismiss",
    operation_id="dismissMyAnnouncementBanner",
    summary="收起横幅级别公告（幂等）",
    response_model=DismissAnnouncementBannerResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        DismissAnnouncementBannerResponse(version_id=_SAMPLE_VER_ID, dismissed_at=_SAMPLE_TIME),
        errors={
            401: _AUTH_REQUIRED_ERR,
            403: _ACK_REQUIRED_ERR,
            404: _NOT_FOUND_ERR,
            409: _STATE_CONFLICT_ERR,
        },
    ),
)
async def dismiss_my_announcement_banner(
    source: AnnouncementSource,
    version_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> DismissAnnouncementBannerResponse:
    return await service.dismiss_my_announcement_banner(
        platform_session,
        auth_session=auth_session,
        source=source,
        version_id=version_id,
        clock=clock,
    )
