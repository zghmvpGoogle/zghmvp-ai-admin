"""审计日志查询与带水印同步导出路由（单一标签 audit；只提供 GET 与导出 POST，严禁任何修改或删除路由）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.responses import Response

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import (
    AUDIT_LOG_EXPORT,
    AUDIT_LOG_READ,
    PLATFORM_AUDIT_EXPORT,
    PLATFORM_AUDIT_READ,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantCrossDbReadSessions, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.audit import service
from app.modules.audit.schemas import (
    AuditActorType,
    AuditDetailItem,
    AuditOutcome,
    ExportPlatformAuditLogsRequest,
    ExportTenantAuditEventsRequest,
    PlatformAuditActionItem,
    PlatformAuditActionListResponse,
    PlatformAuditActor,
    PlatformAuditLogItem,
    PlatformAuditLogListResponse,
    TenantAuditActionItem,
    TenantAuditActionListResponse,
    TenantAuditActor,
    TenantAuditActorType,
    TenantAuditCategory,
    TenantAuditEventItem,
    TenantAuditEventListResponse,
    TenantAuditOutcome,
)

router = APIRouter(tags=["audit"])

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_SAMPLE_XLSX_B64 = "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA=="
_SAMPLE_ID = UUID("00000000-0000-4000-8000-000000000901")
_SAMPLE_ACC_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_TIME = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_RANGE_TOO_WIDE_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="审计查询时间跨度不能超过 366 天",
    detail={
        "fields": [
            {
                "loc": ["query", "occurred_to"],
                "code": "audit_range_too_wide",
                "message": "审计查询时间跨度不能超过 366 天",
            }
        ]
    },
)
_EXPORT_ROW_LIMIT_EXAMPLE = ErrorResponse(
    code=ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
    message="符合条件的审计记录共 12000 行，超过单次导出上限 10000 行，请缩小筛选范围后重试",
    detail={"row_count": 12000, "limit": 10000},
)

_PLATFORM_LOG_LIST_EXAMPLE = PlatformAuditLogListResponse(
    items=[
        PlatformAuditLogItem(
            id=_SAMPLE_ID,
            occurred_at=_SAMPLE_TIME,
            actor_type=AuditActorType.ACCOUNT,
            actor=PlatformAuditActor(account_id=_SAMPLE_ACC_ID, username="admin", display_name="平台管理员"),
            actor_description=None,
            action="tenant.status_changed",
            action_label="变更租户状态",
            target_type="tenant",
            target_id=str(_SAMPLE_ID),
            outcome=AuditOutcome.ALLOWED,
            denied_reason=None,
            reason=None,
            request_id="req-audit-001",
            client_ip="127.0.0.1",
            detail=[AuditDetailItem(key="tenant_code", label="租户编码", value="acme")],
        )
    ],
    total=1,
    page=1,
    page_size=20,
)

_PLATFORM_ACTIONS_EXAMPLE = PlatformAuditActionListResponse(
    items=[PlatformAuditActionItem(action="tenant.status_changed", label="变更租户状态")]
)

_TENANT_EVENT_LIST_EXAMPLE = TenantAuditEventListResponse(
    items=[
        TenantAuditEventItem(
            id=_SAMPLE_ID,
            occurred_at=_SAMPLE_TIME,
            category=TenantAuditCategory.OPERATION,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor=TenantAuditActor(
                account_id=_SAMPLE_ACC_ID,
                employee_id=_SAMPLE_EMP_ID,
                username="zhang_r1",
                display_name="员工甲一",
                employee_no="E1001",
            ),
            actor_description=None,
            action="employee.created",
            action_label="新建员工",
            target_type="employee",
            target_id=str(_SAMPLE_EMP_ID),
            outcome=TenantAuditOutcome.ALLOWED,
            denied_reason=None,
            request_id="req-audit-002",
            detail=[AuditDetailItem(key="employee_no", label="工号", value="E1001")],
        )
    ],
    total=1,
    page=1,
    page_size=20,
)

_TENANT_ACTIONS_EXAMPLE = TenantAuditActionListResponse(
    items=[
        TenantAuditActionItem(
            action="employee.created",
            label="新建员工",
            category=TenantAuditCategory.OPERATION,
        )
    ]
)


@router.get(
    "/platform/audit-logs",
    operation_id="listPlatformAuditLogs",
    summary="按时间范围与条件分页查询平台审计日志",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AUDIT_READ),
    responses=contract_examples(
        _PLATFORM_LOG_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _RANGE_TOO_WIDE_EXAMPLE,
        },
    ),
)
async def list_platform_audit_logs(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    occurred_from: Annotated[datetime, Query(description="起始时间（必填，跨度不超过 366 天）")],
    occurred_to: Annotated[datetime, Query(description="截止时间（必填，跨度不超过 366 天）")],
    action: Annotated[str | None, Query(max_length=100, description="动作码筛选")] = None,
    actor_type: Annotated[AuditActorType | None, Query(description="执行者类型筛选")] = None,
    actor_account_id: Annotated[UUID | None, Query(description="执行账号编号筛选")] = None,
    target_type: Annotated[str | None, Query(max_length=64, description="目标类型筛选")] = None,
    target_id: Annotated[str | None, Query(max_length=128, description="目标编号筛选")] = None,
    outcome: Annotated[AuditOutcome | None, Query(description="操作结果筛选")] = None,
    request_id: Annotated[str | None, Query(max_length=128, description="请求编号筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=500, description="每页条数")] = 20,
) -> PlatformAuditLogListResponse:
    return await service.list_platform_audit_logs(
        platform_session,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        action=action,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        request_id=request_id,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/platform/audit-logs/exports",
    operation_id="exportPlatformAuditLogs",
    summary="同步导出带水印的平台审计日志 .xlsx 文件（先提交导出审计再流式返回）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AUDIT_EXPORT),
    responses={
        200: {
            "description": "带水印的平台审计日志 .xlsx 文件流",
            "content": {
                _XLSX_MEDIA_TYPE: {
                    "schema": {"type": "string", "format": "binary"},
                    "example": _SAMPLE_XLSX_B64,
                }
            },
        },
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_EXAMPLE.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_ROW_LIMIT_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def export_platform_audit_logs(
    payload: ExportPlatformAuditLogsRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> Response:
    return await service.export_platform_audit_logs(
        platform_session,
        auth_session=auth_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/platform/audit-actions",
    operation_id="listPlatformAuditActions",
    summary="查询已登记的平台审计动作中文选项列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_AUDIT_READ),
    responses=contract_examples(
        _PLATFORM_ACTIONS_EXAMPLE,
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def list_platform_audit_actions(
    _auth_session: CurrentSessionDep,
) -> PlatformAuditActionListResponse:
    return service.list_platform_audit_actions()


@router.get(
    "/tenant/audit-events",
    operation_id="listTenantAuditEvents",
    summary="按时间范围与条件分页查询本租户审计日志",
    openapi_extra=route_policy(RouteCategory.TENANT, AUDIT_LOG_READ),
    responses=contract_examples(
        _TENANT_EVENT_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _RANGE_TOO_WIDE_EXAMPLE,
        },
    ),
)
async def list_tenant_audit_events(
    _ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    occurred_from: Annotated[datetime, Query(description="起始时间（必填，跨度不超过 366 天）")],
    occurred_to: Annotated[datetime, Query(description="截止时间（必填，跨度不超过 366 天）")],
    category: Annotated[TenantAuditCategory | None, Query(description="审计类别筛选")] = None,
    action: Annotated[str | None, Query(max_length=100, description="动作码筛选")] = None,
    actor_type: Annotated[TenantAuditActorType | None, Query(description="执行者类型筛选")] = None,
    actor_employee_id: Annotated[UUID | None, Query(description="执行员工编号筛选")] = None,
    target_type: Annotated[str | None, Query(max_length=64, description="目标类型筛选")] = None,
    target_id: Annotated[str | None, Query(max_length=128, description="目标编号筛选")] = None,
    outcome: Annotated[TenantAuditOutcome | None, Query(description="操作结果筛选")] = None,
    request_id: Annotated[str | None, Query(max_length=128, description="请求编号筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=500, description="每页条数")] = 20,
) -> TenantAuditEventListResponse:
    platform_session, tenant_session = sessions
    return await service.list_tenant_audit_events(
        tenant_session,
        platform_session,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        category=category,
        action=action,
        actor_type=actor_type,
        actor_employee_id=actor_employee_id,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        request_id=request_id,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/tenant/audit-events/exports",
    operation_id="exportTenantAuditEvents",
    summary="同步导出带水印的本租户审计日志 .xlsx 文件（先提交数据访问审计再流式返回）",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, AUDIT_LOG_EXPORT),
    responses={
        200: {
            "description": "带水印的租户审计日志 .xlsx 文件流",
            "content": {
                _XLSX_MEDIA_TYPE: {
                    "schema": {"type": "string", "format": "binary"},
                    "example": _SAMPLE_XLSX_B64,
                }
            },
        },
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_EXAMPLE.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_ROW_LIMIT_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def export_tenant_audit_events(
    payload: ExportTenantAuditEventsRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> Response:
    return await service.export_tenant_audit_events(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/tenant/audit-actions",
    operation_id="listTenantAuditActions",
    summary="查询已登记的租户审计动作中文选项列表",
    openapi_extra=route_policy(RouteCategory.TENANT, AUDIT_LOG_READ),
    responses=contract_examples(
        _TENANT_ACTIONS_EXAMPLE,
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def list_tenant_audit_actions(
    _ctx: TenantContextDep,
    category: Annotated[TenantAuditCategory | None, Query(description="按审计类别过滤")] = None,
) -> TenantAuditActionListResponse:
    return service.list_tenant_audit_actions(category=category)
