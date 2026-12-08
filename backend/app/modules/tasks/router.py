"""任务中心只读路由：我的任务（限用途）、租户全部任务与平台全部任务（单一标签 tasks）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import PLATFORM_TASK_READ, TASK_ITEM_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantCrossDbReadSessions
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.tasks import service
from app.modules.tasks.schemas import (
    TaskInitiatorSummary,
    TaskItem,
    TaskListResponse,
    TaskProgressInfo,
    TaskResultAction,
    TaskStatus,
)

router = APIRouter(tags=["tasks"])

_SAMPLE_TASK_ID = UUID("00000000-0000-4000-8000-000000000801")
_SAMPLE_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_TIME = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_TENANT_UNAVAILABLE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_UNAVAILABLE,
    message="您在该租户的成员资格已停用",
    detail={"reason": "membership_disabled"},
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="任务不存在", detail=None)

_SAMPLE_TASK_ITEM = TaskItem(
    task_id=_SAMPLE_TASK_ID,
    kind="exports.generate",
    kind_label="数据导出",
    title="导出员工列表",
    status=TaskStatus.SUCCEEDED,
    progress=TaskProgressInfo(done=120, total=120, percent=100),
    stage_label="导出已完成",
    error_message=None,
    retryable=False,
    retry_operation=None,
    result_action=TaskResultAction(type="download_export", subject_id=str(_SAMPLE_TASK_ID)),
    subject_type="export_job",
    subject_id=str(_SAMPLE_TASK_ID),
    initiator=TaskInitiatorSummary(account_id=_SAMPLE_ACCOUNT_ID, display_name="管理员"),
    run_no=1,
    attempts=1,
    state_version=3,
    created_at=_SAMPLE_TIME,
    started_at=_SAMPLE_TIME,
    finished_at=_SAMPLE_TIME,
)

_SAMPLE_TASK_LIST = TaskListResponse(items=[_SAMPLE_TASK_ITEM], total=1, page=1, page_size=20)


@router.get(
    "/me/tasks",
    operation_id="listMyTasks",
    summary="查询当前工作区下由本人发起的任务列表",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _SAMPLE_TASK_LIST,
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_UNAVAILABLE_EXAMPLE},
    ),
)
async def list_my_tasks(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    status: Annotated[TaskStatus | None, Query(description="按任务状态筛选")] = None,
    kind: Annotated[str | None, Query(max_length=64, description="按任务类型筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=500, description="每页条数")] = 20,
) -> TaskListResponse:
    return await service.list_my_tasks(
        platform_session,
        auth_session=auth_session,
        status=status,
        kind=kind,
        page=page,
        page_size=page_size,
        clock=clock,
    )


@router.get(
    "/me/tasks/{task_id}",
    operation_id="getMyTask",
    summary="查询当前工作区下由本人发起的单条任务详情",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _SAMPLE_TASK_ITEM,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _TENANT_UNAVAILABLE_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_my_task(
    task_id: UUID,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> TaskItem:
    return await service.get_my_task(
        platform_session,
        auth_session=auth_session,
        task_id=task_id,
        clock=clock,
    )


@router.get(
    "/tenant/tasks",
    operation_id="listTenantTasks",
    summary="查询本租户全部业务任务列表",
    openapi_extra=route_policy(RouteCategory.TENANT, TASK_ITEM_READ),
    responses=contract_examples(
        _SAMPLE_TASK_LIST,
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def list_tenant_tasks(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    status: Annotated[TaskStatus | None, Query(description="按任务状态筛选")] = None,
    kind: Annotated[str | None, Query(max_length=64, description="按任务类型筛选")] = None,
    initiator_employee_id: Annotated[UUID | None, Query(description="按发起人员工编号筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=500, description="每页条数")] = 20,
) -> TaskListResponse:
    platform_session, tenant_session = sessions
    return await service.list_tenant_tasks(
        ctx,
        platform_session,
        tenant_session,
        status=status,
        kind=kind,
        initiator_employee_id=initiator_employee_id,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/platform/tasks",
    operation_id="listPlatformTasks",
    summary="查询平台级全部任务列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TASK_READ),
    responses=contract_examples(
        _SAMPLE_TASK_LIST,
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def list_platform_tasks(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    status: Annotated[TaskStatus | None, Query(description="按任务状态筛选")] = None,
    kind: Annotated[str | None, Query(max_length=64, description="按任务类型筛选")] = None,
    initiator_account_id: Annotated[UUID | None, Query(description="按发起人账号编号筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=500, description="每页条数")] = 20,
) -> TaskListResponse:
    return await service.list_platform_tasks(
        platform_session,
        status=status,
        kind=kind,
        initiator_account_id=initiator_account_id,
        page=page,
        page_size=page_size,
    )
