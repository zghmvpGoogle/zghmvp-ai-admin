"""高危双人审批接口路由：平台侧 6 个接口与租户侧 6 个接口（单一标签 approvals）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import APPROVAL_REQUEST_READ, PLATFORM_APPROVAL_READ
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, SettingsDep, TenantCrossDbReadSessions, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.approvals import service
from app.modules.approvals.schemas import (
    ApprovalAction,
    ApprovalActorSummary,
    ApprovalDetail,
    ApprovalListItem,
    ApprovalListResponse,
    ApprovalMineFilter,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
    CancelApprovalRequest,
    CreatePlatformApprovalRequest,
    CreateTenantApprovalRequest,
    DecideApprovalRequest,
    ListPlatformApprovalsQuery,
    ListTenantApprovalsQuery,
)

router = APIRouter(tags=["approvals"])

_SAMPLE_APPROVAL_ID = UUID("00000000-0000-4000-8000-000000000801")
_SAMPLE_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000001")
_SAMPLE_TARGET_ID = UUID("00000000-0000-4000-8000-000000000002")
_SAMPLE_TENANT_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_CREATED_AT = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
_SAMPLE_EXPIRES_AT = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)

_PLATFORM_APPROVAL_ITEM_EXAMPLE = ApprovalListItem(
    approval_id=_SAMPLE_APPROVAL_ID,
    scope=ApprovalScope.PLATFORM,
    action=ApprovalAction.BAN_PLATFORM_ACCOUNT,
    mode=ApprovalMode.PLATFORM_WEB_DUAL,
    status=ApprovalStatus.PENDING,
    tenant_id=None,
    tenant_code=None,
    tenant_name=None,
    target_key=f"account:{_SAMPLE_TARGET_ID}",
    target_snapshot={
        "account_id": str(_SAMPLE_TARGET_ID),
        "username": "operator_a",
        "display_name": "运营人员",
        "email": "operator_a@example.com",
    },
    initiator=ApprovalActorSummary(
        account_id=_SAMPLE_ACCOUNT_ID,
        username="admin",
        display_name="平台管理员",
    ),
    created_at=_SAMPLE_CREATED_AT,
    expires_at=_SAMPLE_EXPIRES_AT,
    can_approve=False,
    cannot_approve_reason="不能审批本人发起的高危申请",
    export_download=None,
)
_PLATFORM_APPROVAL_DETAIL_EXAMPLE = ApprovalDetail(
    **_PLATFORM_APPROVAL_ITEM_EXAMPLE.model_dump(),
    reason="账号存在异常操作，需封禁处理",
    payload={"account_id": str(_SAMPLE_TARGET_ID)},
    decided_by=None,
    decided_at=None,
    decision_channel=None,
    decision_comment=None,
    cli_operator=None,
    cli_os_user=None,
    cli_hostname=None,
    executed_at=None,
    execution_result=None,
    failure_reason=None,
    version=1,
)
_PLATFORM_APPROVAL_LIST_EXAMPLE = ApprovalListResponse(
    items=[_PLATFORM_APPROVAL_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)

_TENANT_APPROVAL_ITEM_EXAMPLE = ApprovalListItem(
    approval_id=_SAMPLE_APPROVAL_ID,
    scope=ApprovalScope.TENANT,
    action=ApprovalAction.GRANT_TENANT_ADMIN,
    mode=ApprovalMode.TENANT_DUAL,
    status=ApprovalStatus.PENDING,
    tenant_id=_SAMPLE_TENANT_ID,
    tenant_code="alpha",
    tenant_name="阿尔法集团",
    target_key=f"employee:{_SAMPLE_TARGET_ID}",
    target_snapshot={
        "employee_id": str(_SAMPLE_TARGET_ID),
        "account_id": str(_SAMPLE_ACCOUNT_ID),
        "display_name": "李华",
        "employee_no": "E002",
    },
    initiator=ApprovalActorSummary(
        account_id=_SAMPLE_ACCOUNT_ID,
        username="zhangming",
        display_name="张明",
    ),
    created_at=_SAMPLE_CREATED_AT,
    expires_at=_SAMPLE_EXPIRES_AT,
    can_approve=True,
    cannot_approve_reason=None,
    export_download=None,
)
_TENANT_APPROVAL_DETAIL_EXAMPLE = ApprovalDetail(
    **_TENANT_APPROVAL_ITEM_EXAMPLE.model_dump(),
    reason="增补第二名租户管理员",
    payload={
        "employee_id": str(_SAMPLE_TARGET_ID),
        "account_id": str(_SAMPLE_ACCOUNT_ID),
    },
    decided_by=None,
    decided_at=None,
    decision_channel=None,
    decision_comment=None,
    cli_operator=None,
    cli_os_user=None,
    cli_hostname=None,
    executed_at=None,
    execution_result=None,
    failure_reason=None,
    version=1,
)
_TENANT_APPROVAL_LIST_EXAMPLE = ApprovalListResponse(
    items=[_TENANT_APPROVAL_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)

_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="高危审批单不存在",
    detail=None,
)
_VALIDATION_FAILED_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="请求参数校验失败",
    detail={"fields": [{"loc": ["body", "reason"], "code": "string_too_short", "message": "请输入申请原因"}]},
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="无权发起该高危操作审批",
    detail=None,
)
_SELF_REVIEW_EXAMPLE = ErrorResponse(
    code=ErrorCode.APPROVAL_SELF_REVIEW,
    message="不能审批本人发起的高危申请",
    detail={"reason": "same_account"},
)
_STATE_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.APPROVAL_STATE_CONFLICT,
    message="该目标已有待处理的高危审批单",
    detail={"status": "pending", "reason": "duplicate_pending"},
)
_NO_SECOND_APPROVER_EXAMPLE = ErrorResponse(
    code=ErrorCode.APPROVAL_NO_SECOND_APPROVER,
    message="当前租户仅有一名可用租户管理员，请先补位第二名租户管理员后再发起此申请",
    detail=None,
)


@router.post(
    "/platform/approvals",
    operation_id="createPlatformApproval",
    summary="发起平台高危操作审批",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(
        _PLATFORM_APPROVAL_DETAIL_EXAMPLE,
        status_code=201,
        errors={
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
        },
    ),
)
async def create_platform_approval(
    payload: CreatePlatformApprovalRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.create_platform_approval(
        platform_session,
        auth_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/platform/approvals",
    operation_id="listPlatformApprovals",
    summary="查询平台高危审批单列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(_PLATFORM_APPROVAL_LIST_EXAMPLE),
)
async def list_platform_approvals(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    scope: Annotated[
        ApprovalScope | None,
        Query(description="审批范围（platform 或 tenant，后者仅含跨层级单）"),
    ] = None,
    status: Annotated[ApprovalStatus | None, Query(description="审批状态筛选")] = None,
    mine: Annotated[ApprovalMineFilter | None, Query(description="与我相关筛选（initiated / to_review）")] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> ApprovalListResponse:
    return await service.list_platform_approvals(
        platform_session,
        auth_session,
        ListPlatformApprovalsQuery(
            scope=scope,
            status=status,
            mine=mine,
            page=page,
            page_size=page_size,
        ),
        clock=clock,
    )


@router.get(
    "/platform/approvals/{approval_id}",
    operation_id="getPlatformApproval",
    summary="查询平台高危审批单详情",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(
        _PLATFORM_APPROVAL_DETAIL_EXAMPLE,
        errors={404: _NOT_FOUND_EXAMPLE},
    ),
)
async def get_platform_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.get_platform_approval(
        platform_session,
        auth_session,
        approval_id=approval_id,
        clock=clock,
    )


@router.post(
    "/platform/approvals/{approval_id}/approve",
    operation_id="approvePlatformApproval",
    summary="批准平台高危审批单并立即执行",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(
        _PLATFORM_APPROVAL_DETAIL_EXAMPLE,
        errors={
            403: _SELF_REVIEW_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def approve_platform_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: DecideApprovalRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.approve_platform_approval(
        platform_session,
        auth_session,
        approval_id=approval_id,
        payload=payload,
        publisher=publisher,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.post(
    "/platform/approvals/{approval_id}/reject",
    operation_id="rejectPlatformApproval",
    summary="拒绝平台高危审批单",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(
        _PLATFORM_APPROVAL_DETAIL_EXAMPLE,
        errors={
            403: _SELF_REVIEW_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def reject_platform_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: DecideApprovalRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.reject_platform_approval(
        platform_session,
        auth_session,
        approval_id=approval_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/platform/approvals/{approval_id}/cancel",
    operation_id="cancelPlatformApproval",
    summary="撤回平台高危审批单",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_APPROVAL_READ),
    responses=contract_examples(
        _PLATFORM_APPROVAL_DETAIL_EXAMPLE,
        errors={
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def cancel_platform_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: CancelApprovalRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.cancel_platform_approval(
        platform_session,
        auth_session,
        approval_id=approval_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/approvals",
    operation_id="createTenantApproval",
    summary="发起租户高危操作审批",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(
        _TENANT_APPROVAL_DETAIL_EXAMPLE,
        status_code=201,
        errors={
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _NO_SECOND_APPROVER_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
        },
    ),
)
async def create_tenant_approval(
    payload: CreateTenantApprovalRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.create_tenant_approval(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/tenant/approvals",
    operation_id="listTenantApprovals",
    summary="查询租户高危审批单列表",
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(_TENANT_APPROVAL_LIST_EXAMPLE),
)
async def list_tenant_approvals(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
    status: Annotated[ApprovalStatus | None, Query(description="审批状态筛选")] = None,
    mine: Annotated[ApprovalMineFilter | None, Query(description="与我相关筛选（initiated / to_review）")] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> ApprovalListResponse:
    platform_session, tenant_session = sessions
    return await service.list_tenant_approvals(
        ctx,
        tenant_session,
        platform_session,
        ListTenantApprovalsQuery(
            status=status,
            mine=mine,
            page=page,
            page_size=page_size,
        ),
        clock=clock,
    )


@router.get(
    "/tenant/approvals/{approval_id}",
    operation_id="getTenantApproval",
    summary="查询租户高危审批单详情",
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(
        _TENANT_APPROVAL_DETAIL_EXAMPLE,
        errors={404: _NOT_FOUND_EXAMPLE},
    ),
)
async def get_tenant_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
) -> ApprovalDetail:
    platform_session, tenant_session = sessions
    return await service.get_tenant_approval(
        ctx,
        tenant_session,
        platform_session,
        approval_id=approval_id,
        clock=clock,
    )


@router.post(
    "/tenant/approvals/{approval_id}/approve",
    operation_id="approveTenantApproval",
    summary="批准租户高危审批单并立即执行",
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(
        _TENANT_APPROVAL_DETAIL_EXAMPLE,
        errors={
            403: _SELF_REVIEW_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def approve_tenant_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: DecideApprovalRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.approve_tenant_approval(
        ctx,
        tenant_session,
        platform_session,
        approval_id=approval_id,
        payload=payload,
        publisher=publisher,
        storage_root=settings.file_storage_root,
        clock=clock,
    )


@router.post(
    "/tenant/approvals/{approval_id}/reject",
    operation_id="rejectTenantApproval",
    summary="拒绝租户高危审批单",
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(
        _TENANT_APPROVAL_DETAIL_EXAMPLE,
        errors={
            403: _SELF_REVIEW_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def reject_tenant_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: DecideApprovalRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.reject_tenant_approval(
        ctx,
        tenant_session,
        platform_session,
        approval_id=approval_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/approvals/{approval_id}/cancel",
    operation_id="cancelTenantApproval",
    summary="撤回租户高危审批单",
    openapi_extra=route_policy(RouteCategory.TENANT, APPROVAL_REQUEST_READ),
    responses=contract_examples(
        _TENANT_APPROVAL_DETAIL_EXAMPLE,
        errors={
            404: _NOT_FOUND_EXAMPLE,
            409: _STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def cancel_tenant_approval(
    approval_id: Annotated[UUID, Path(description="审批单编号")],
    payload: CancelApprovalRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ApprovalDetail:
    return await service.cancel_tenant_approval(
        ctx,
        tenant_session,
        platform_session,
        approval_id=approval_id,
        payload=payload,
        clock=clock,
    )
