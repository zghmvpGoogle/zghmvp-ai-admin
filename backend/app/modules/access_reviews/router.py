"""租户季度权限复核管理路由（单一标签 access_reviews）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, status

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    AUTH_ACCESS_REVIEW_DECIDE,
    AUTH_ACCESS_REVIEW_MANAGE,
    AUTH_ACCESS_REVIEW_READ,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.access_reviews import service
from app.modules.access_reviews.schemas import (
    AccessReviewCampaignDetail,
    AccessReviewCampaignListItem,
    AccessReviewCampaignListResponse,
    AccessReviewCampaignStatus,
    AccessReviewDecision,
    AccessReviewGrantKind,
    AccessReviewItemListResponse,
    AccessReviewItemView,
    AccessReviewTriggerMode,
    CancelAccessReviewCampaignRequest,
    CreateAccessReviewCampaignRequest,
    DecideAccessReviewItemRequest,
    DecideAccessReviewItemResponse,
    ListAccessReviewCampaignsQuery,
    ListAccessReviewItemsQuery,
)

router = APIRouter(prefix="/tenant/access-reviews", tags=["access_reviews"])

_SAMPLE_CAMPAIGN_ID = UUID("00000000-0000-4000-8000-000000000901")
_SAMPLE_ITEM_ID = UUID("00000000-0000-4000-8000-000000000902")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_CREATOR_ID = UUID("00000000-0000-4000-8000-000000000302")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_REF_ID = UUID("00000000-0000-4000-8000-000000000401")
_SAMPLE_TS = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="权限复核批次不存在", detail=None)
_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.ACCESS_REVIEW_STATE_CONFLICT,
    message="该权限复核批次已结束，无法继续操作",
    detail=None,
)
_LAST_ADMIN_EXAMPLE = ErrorResponse(
    code=ErrorCode.LAST_TENANT_ADMIN,
    message="操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员",
    detail=None,
)

_SAMPLE_CAMPAIGN = AccessReviewCampaignListItem(
    campaign_id=_SAMPLE_CAMPAIGN_ID,
    period_code="2026-Q4",
    title="2026-Q4 季度权限复核",
    trigger_mode=AccessReviewTriggerMode.MANUAL,
    status=AccessReviewCampaignStatus.IN_PROGRESS,
    total_items=4,
    decided_items=1,
    pending_items=3,
    version=1,
    created_by_employee_id=_SAMPLE_CREATOR_ID,
    created_by_display_name="租户管理员",
    completed_at=None,
    created_at=_SAMPLE_TS,
    updated_at=_SAMPLE_TS,
)
_CAMPAIGN_LIST_EXAMPLE = AccessReviewCampaignListResponse(
    items=[_SAMPLE_CAMPAIGN],
    total=1,
    page=1,
    page_size=20,
)
_CAMPAIGN_DETAIL_EXAMPLE = AccessReviewCampaignDetail(
    **_SAMPLE_CAMPAIGN.model_dump(),
    visible_total_items=4,
    visible_decided_items=1,
    visible_pending_items=3,
    visible_retained_items=1,
    visible_revoked_items=0,
)
_SAMPLE_ITEM = AccessReviewItemView(
    item_id=_SAMPLE_ITEM_ID,
    campaign_id=_SAMPLE_CAMPAIGN_ID,
    subject_employee_id=_SAMPLE_EMP_ID,
    subject_display_name="员工甲一",
    subject_type="member",
    subject_employee_no="E001",
    department_id=_SAMPLE_DEPT_ID,
    department_name="销售一部",
    grant_kind=AccessReviewGrantKind.ROLE_ASSIGNMENT,
    grant_ref_id=_SAMPLE_REF_ID,
    grant_label="角色：部门经理（dept_manager）",
    decision=AccessReviewDecision.PENDING,
    decided_by_employee_id=None,
    decided_by_display_name=None,
    decision_note=None,
    decided_at=None,
    revoke_applied=False,
    can_decide=True,
    created_at=_SAMPLE_TS,
)
_ITEM_LIST_EXAMPLE = AccessReviewItemListResponse(
    items=[_SAMPLE_ITEM],
    total=1,
    page=1,
    page_size=20,
)
_DECIDE_RESPONSE_EXAMPLE = DecideAccessReviewItemResponse(
    item=_SAMPLE_ITEM.model_copy(
        update={
            "decision": AccessReviewDecision.RETAIN,
            "decided_by_employee_id": _SAMPLE_CREATOR_ID,
            "decided_by_display_name": "租户管理员",
            "decision_note": "仍在岗且业务需要",
            "decided_at": _SAMPLE_TS,
            "can_decide": False,
        }
    ),
    campaign=_SAMPLE_CAMPAIGN.model_copy(
        update={
            "decided_items": 2,
            "pending_items": 2,
            "version": 2,
        }
    ),
)


@router.get(
    "/campaigns",
    operation_id="listAccessReviewCampaigns",
    summary="分页查询本租户权限复核批次列表",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_READ),
    responses=contract_examples(
        _CAMPAIGN_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_access_review_campaigns(
    ctx: TenantContextDep,
    query: Annotated[ListAccessReviewCampaignsQuery, Query()],
    tenant_session: TenantReadSession,
) -> AccessReviewCampaignListResponse:
    return await service.list_access_review_campaigns(ctx, tenant_session, query=query)


@router.post(
    "/campaigns",
    status_code=status.HTTP_201_CREATED,
    operation_id="createAccessReviewCampaign",
    summary="手动发起新的权限复核批次并向负责人发送站内提醒",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_MANAGE),
    responses=contract_examples(
        _CAMPAIGN_DETAIL_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def create_access_review_campaign(
    ctx: TenantContextDep,
    payload: CreateAccessReviewCampaignRequest,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AccessReviewCampaignDetail:
    return await service.create_access_review_campaign(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/campaigns/{campaign_id}",
    operation_id="getAccessReviewCampaign",
    summary="查看权限复核批次详情与当前用户可见范围内的复核统计",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_READ),
    responses=contract_examples(
        _CAMPAIGN_DETAIL_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_access_review_campaign(
    ctx: TenantContextDep,
    campaign_id: Annotated[UUID, Path(description="复核批次编号")],
    tenant_session: TenantReadSession,
) -> AccessReviewCampaignDetail:
    return await service.get_access_review_campaign(ctx, tenant_session, campaign_id=campaign_id)


@router.post(
    "/campaigns/{campaign_id}/cancel",
    operation_id="cancelAccessReviewCampaign",
    summary="取消进行中的权限复核批次",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_MANAGE),
    responses=contract_examples(
        _SAMPLE_CAMPAIGN.model_copy(
            update={
                "status": AccessReviewCampaignStatus.CANCELLED,
                "version": 2,
            }
        ),
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _CONFLICT_EXAMPLE,
        },
    ),
)
async def cancel_access_review_campaign(
    ctx: TenantContextDep,
    campaign_id: Annotated[UUID, Path(description="复核批次编号")],
    payload: CancelAccessReviewCampaignRequest,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> AccessReviewCampaignListItem:
    return await service.cancel_access_review_campaign(
        ctx,
        tenant_session,
        platform_session,
        campaign_id=campaign_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/campaigns/{campaign_id}/items",
    operation_id="listAccessReviewItems",
    summary="分页查询当前用户管辖部门域内的权限复核明细条目",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_READ),
    responses=contract_examples(
        _ITEM_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def list_access_review_items(
    ctx: TenantContextDep,
    campaign_id: Annotated[UUID, Path(description="复核批次编号")],
    query: Annotated[ListAccessReviewItemsQuery, Query()],
    tenant_session: TenantReadSession,
) -> AccessReviewItemListResponse:
    return await service.list_access_review_items(ctx, tenant_session, campaign_id=campaign_id, query=query)


@router.post(
    "/campaigns/{campaign_id}/items/{item_id}/decide",
    operation_id="decideAccessReviewItem",
    summary="对单条权限复核明细提交保留或收回决定（禁止自审，收回时实时删除底层授权并保底最后一名租户管理员）",
    openapi_extra=route_policy(RouteCategory.TENANT, AUTH_ACCESS_REVIEW_DECIDE),
    responses=contract_examples(
        _DECIDE_RESPONSE_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _LAST_ADMIN_EXAMPLE,
        },
    ),
)
async def decide_access_review_item(
    ctx: TenantContextDep,
    campaign_id: Annotated[UUID, Path(description="复核批次编号")],
    item_id: Annotated[UUID, Path(description="复核条目编号")],
    payload: DecideAccessReviewItemRequest,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DecideAccessReviewItemResponse:
    return await service.decide_access_review_item(
        ctx,
        tenant_session,
        platform_session,
        campaign_id=campaign_id,
        item_id=item_id,
        payload=payload,
        publisher=publisher,
        clock=clock,
    )
