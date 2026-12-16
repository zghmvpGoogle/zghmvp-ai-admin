"""功能套餐领域业务服务：套餐查询、新建、编辑（乐观锁）、停用/启用、权限码选项与下游查询原语。

不注册为 AI 工具：功能套餐管理属于平台高敏基础设施操作，按已签定 AI 工具清单全部禁止开放给 AI 智能体。
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from psycopg import errors as psycopg_errors
from pydantic import JsonValue
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.permissions import (
    PermissionScope,
    find_permission_descriptor,
    list_grouped_permission_options,
)
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.tenants import Tenant
from app.modules.plans.schemas import (
    CreatePlanRequest,
    PlanDetailResponse,
    PlanListItem,
    PlanListResponse,
    PlanPermissionOptionGroup,
    PlanPermissionOptionItem,
    PlanQuotas,
    UpdatePlanRequest,
)


def _to_plan_quotas(plan: Plan) -> PlanQuotas:
    return PlanQuotas(
        max_users=plan.max_users,
        storage_quota_gb=plan.storage_quota_gb,
        max_concurrent_tasks=plan.max_concurrent_tasks,
        ai_monthly_token_quota=plan.ai_monthly_token_quota,
        ai_requests_per_user_per_minute=plan.ai_requests_per_user_per_minute,
        max_analysis_projects=plan.max_analysis_projects,
        max_analysis_concurrent_runs=plan.max_analysis_concurrent_runs,
        max_analysis_schedules=plan.max_analysis_schedules,
        max_analysis_share_links=plan.max_analysis_share_links,
        analysis_history_retention_days=plan.analysis_history_retention_days,
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _to_plan_list_item(plan: Plan, *, tenant_count: int) -> PlanListItem:
    return PlanListItem(
        plan_id=plan.id,
        code=plan.code,
        name=plan.name,
        status=plan.status,
        permission_count=len(plan.permission_codes),
        quotas=_to_plan_quotas(plan),
        tenant_count=tenant_count,
        updated_at=_as_utc(plan.updated_at),
    )


def _to_plan_detail(plan: Plan, *, tenant_count: int) -> PlanDetailResponse:
    return PlanDetailResponse(
        plan_id=plan.id,
        code=plan.code,
        name=plan.name,
        status=plan.status,
        permission_count=len(plan.permission_codes),
        quotas=_to_plan_quotas(plan),
        tenant_count=tenant_count,
        updated_at=_as_utc(plan.updated_at),
        permission_codes=list(plan.permission_codes),
        version=plan.version,
    )


def _validate_and_normalize_tenant_permission_codes(permission_codes: Sequence[str]) -> list[str]:
    """校验权限码集合：只接受权限目录中已登记且为租户类的权限码，拒绝空白、重复、未知与平台类权限码。"""
    fields: list[JsonValue] = []
    seen: set[str] = set()
    validated: list[str] = []

    for idx, raw_code in enumerate(permission_codes):
        if "\x00" in raw_code or not raw_code.strip() or raw_code != raw_code.strip():
            fields.append(
                {
                    "loc": ["body", "permission_codes", idx],
                    "code": "invalid_permission_code",
                    "message": "权限码格式无效，不能为空或包含首尾空白",
                }
            )
            continue

        if raw_code in seen:
            fields.append(
                {
                    "loc": ["body", "permission_codes", idx],
                    "code": "duplicate_permission_code",
                    "message": f"权限码「{raw_code}」重复",
                }
            )
            continue

        descriptor = find_permission_descriptor(raw_code)
        if descriptor is None:
            fields.append(
                {
                    "loc": ["body", "permission_codes", idx],
                    "code": "unknown_permission_code",
                    "message": f"未知的权限码：{raw_code}",
                }
            )
            continue

        if descriptor.scope is not PermissionScope.TENANT:
            fields.append(
                {
                    "loc": ["body", "permission_codes", idx],
                    "code": "non_tenant_permission_code",
                    "message": f"套餐只能包含租户类权限码，不能包含平台权限码：{raw_code}",
                }
            )
            continue

        seen.add(raw_code)
        validated.append(raw_code)

    if fields:
        first_msg = "功能权限码校验失败"
        if isinstance(fields[0], dict):
            candidate = fields[0].get("message")
            if isinstance(candidate, str):
                first_msg = candidate
        raise AppError(ErrorCode.VALIDATION_FAILED, first_msg, detail={"fields": fields})

    return sorted(validated)


def _duplicate_plan_code_error(code: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        f"套餐编码「{code}」已存在",
        detail={
            "fields": [
                {
                    "loc": ["body", "code"],
                    "code": "duplicate_plan_code",
                    "message": "套餐编码已存在",
                }
            ]
        },
    )


def _map_plan_unique_integrity_error(exc: IntegrityError, code: str) -> AppError | None:
    orig = exc.orig
    if isinstance(orig, psycopg_errors.UniqueViolation) and orig.diag.constraint_name == "uq_plans_code":
        return _duplicate_plan_code_error(code)
    return None


# 不注册为 AI 工具：平台功能套餐查询属于平台基础设施管理操作，按签定表禁止开放给 AI。
async def list_plans(
    session: AsyncSession,
    *,
    page: int = 1,
    page_size: int = 20,
    status: PlanStatus | None = None,
) -> PlanListResponse:
    """分页查询功能套餐列表（按编码升序，聚合统计绑定租户数，无 N+1 查询；page_size 超上限按上限截断）。"""
    if page < 1:
        raise ValueError("page 必须为大于等于 1 的整数")
    if page_size < 1:
        raise ValueError("page_size 必须为大于等于 1 的整数")

    effective_page_size = clamp_page_size(page_size)
    filters = [Plan.status == status] if status is not None else []

    total = int((await session.execute(select(func.count(Plan.id)).where(*filters))).scalar_one())
    offset = (page - 1) * effective_page_size

    if total == 0 or offset >= total:
        return PlanListResponse(items=[], total=total, page=page, page_size=effective_page_size)

    tenant_counts_subq = (
        select(
            Tenant.plan_id.label("plan_id"),
            func.count(Tenant.id).label("tenant_count"),
        )
        .group_by(Tenant.plan_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(
                Plan,
                func.coalesce(tenant_counts_subq.c.tenant_count, 0).label("tenant_count"),
            )
            .outerjoin(tenant_counts_subq, tenant_counts_subq.c.plan_id == Plan.id)
            .where(*filters)
            .order_by(Plan.code.asc())
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    items = [_to_plan_list_item(plan, tenant_count=int(tenant_count)) for plan, tenant_count in rows]
    return PlanListResponse(items=items, total=total, page=page, page_size=effective_page_size)


# 不注册为 AI 工具：平台功能套餐详情查询属于平台基础设施管理操作，按签定表禁止开放给 AI。
async def get_plan(session: AsyncSession, plan_id: UUID) -> PlanDetailResponse:
    """按编号查询功能套餐详情（含完整权限码列表、乐观锁版本号与绑定租户数）；不存在报 NOT_FOUND。"""
    tenant_count_subq = select(func.count(Tenant.id)).where(Tenant.plan_id == Plan.id).correlate(Plan).scalar_subquery()
    row = (
        await session.execute(
            select(Plan, func.coalesce(tenant_count_subq, 0).label("tenant_count")).where(Plan.id == plan_id)
        )
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "功能套餐不存在")
    plan, tenant_count = row
    return _to_plan_detail(plan, tenant_count=int(tenant_count))


# 不注册为 AI 工具：可选权限码目录查询服务于平台套餐管理界面，按签定表禁止开放给 AI。
def list_plan_permission_options() -> list[PlanPermissionOptionGroup]:
    """返回按模块分组的已登记租户类权限码选项（未登记任何租户类权限码时返回空列表属预期）。"""
    groups = list_grouped_permission_options(scope=PermissionScope.TENANT)
    return [
        PlanPermissionOptionGroup(
            module=group.module,
            module_title=group.module_title,
            permissions=[PlanPermissionOptionItem(code=item.code, title=item.title) for item in group.permissions],
        )
        for group in groups
    ]


# 不注册为 AI 工具：新建功能套餐属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def create_plan(
    session: AsyncSession,
    *,
    payload: CreatePlanRequest,
    actor_account_id: UUID,
    clock: UtcClock = utc_now,
) -> PlanDetailResponse:
    """新建功能套餐：校验租户类权限码与编码唯一性，写 plan.created 审计并返回版本号为 1 的套餐详情。"""
    normalized_permissions = _validate_and_normalize_tenant_permission_codes(payload.permission_codes)

    existing_id = (await session.execute(select(Plan.id).where(Plan.code == payload.code))).scalar_one_or_none()
    if existing_id is not None:
        raise _duplicate_plan_code_error(payload.code)

    now = read_clock(clock)
    plan = Plan(
        code=payload.code,
        name=payload.name,
        status=PlanStatus.ENABLED,
        permission_codes=normalized_permissions,
        max_users=payload.quotas.max_users,
        storage_quota_gb=payload.quotas.storage_quota_gb,
        max_concurrent_tasks=payload.quotas.max_concurrent_tasks,
        ai_monthly_token_quota=payload.quotas.ai_monthly_token_quota,
        ai_requests_per_user_per_minute=payload.quotas.ai_requests_per_user_per_minute,
        max_analysis_projects=payload.quotas.max_analysis_projects,
        max_analysis_concurrent_runs=payload.quotas.max_analysis_concurrent_runs,
        max_analysis_schedules=payload.quotas.max_analysis_schedules,
        max_analysis_share_links=payload.quotas.max_analysis_share_links,
        analysis_history_retention_days=payload.quotas.analysis_history_retention_days,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(plan)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        mapped = _map_plan_unique_integrity_error(exc, payload.code)
        if mapped is not None:
            raise mapped from exc
        raise

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLAN_CREATED,
        target_type="plan",
        target_id=plan.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "code": plan.code,
            "name": plan.name,
            "status": plan.status.value,
            "version": plan.version,
            "permission_count": len(plan.permission_codes),
            "max_users": plan.max_users,
            "storage_quota_gb": plan.storage_quota_gb,
            "max_concurrent_tasks": plan.max_concurrent_tasks,
            "ai_monthly_token_quota": plan.ai_monthly_token_quota,
            "ai_requests_per_user_per_minute": plan.ai_requests_per_user_per_minute,
            "max_analysis_projects": plan.max_analysis_projects,
            "max_analysis_concurrent_runs": plan.max_analysis_concurrent_runs,
            "max_analysis_schedules": plan.max_analysis_schedules,
            "max_analysis_share_links": plan.max_analysis_share_links,
            "analysis_history_retention_days": plan.analysis_history_retention_days,
        },
    )
    result = _to_plan_detail(plan, tenant_count=0)
    await session.commit()
    return result


# 不注册为 AI 工具：编辑功能套餐属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def update_plan(
    session: AsyncSession,
    *,
    plan_id: UUID,
    payload: UpdatePlanRequest,
    actor_account_id: UUID,
    clock: UtcClock = utc_now,
) -> PlanDetailResponse:
    """编辑功能套餐（乐观锁）：锁行核对版本号，不匹配报 OBJECT_VERSION_CONFLICT；成功版本号加 1 并写审计。"""
    normalized_permissions = _validate_and_normalize_tenant_permission_codes(payload.permission_codes)

    plan = (
        await session.execute(
            select(Plan)
            .where(Plan.id == plan_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "功能套餐不存在")

    if plan.version != payload.version:
        raise AppError(
            ErrorCode.OBJECT_VERSION_CONFLICT,
            "功能套餐已被他人修改，请刷新后重试",
            detail={"current_version": plan.version},
        )

    previous_version = plan.version
    plan.name = payload.name
    plan.permission_codes = normalized_permissions
    plan.max_users = payload.quotas.max_users
    plan.storage_quota_gb = payload.quotas.storage_quota_gb
    plan.max_concurrent_tasks = payload.quotas.max_concurrent_tasks
    plan.ai_monthly_token_quota = payload.quotas.ai_monthly_token_quota
    plan.ai_requests_per_user_per_minute = payload.quotas.ai_requests_per_user_per_minute
    plan.max_analysis_projects = payload.quotas.max_analysis_projects
    plan.max_analysis_concurrent_runs = payload.quotas.max_analysis_concurrent_runs
    plan.max_analysis_schedules = payload.quotas.max_analysis_schedules
    plan.max_analysis_share_links = payload.quotas.max_analysis_share_links
    plan.analysis_history_retention_days = payload.quotas.analysis_history_retention_days
    plan.version = previous_version + 1
    plan.updated_at = read_clock(clock)
    flag_modified(plan, "updated_at")
    await session.flush()

    tenant_count = int(
        (await session.execute(select(func.count(Tenant.id)).where(Tenant.plan_id == plan.id))).scalar_one()
    )
    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLAN_UPDATED,
        target_type="plan",
        target_id=plan.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "code": plan.code,
            "name": plan.name,
            "from_version": previous_version,
            "to_version": plan.version,
            "permission_count": len(plan.permission_codes),
            "max_users": plan.max_users,
            "storage_quota_gb": plan.storage_quota_gb,
            "max_concurrent_tasks": plan.max_concurrent_tasks,
            "ai_monthly_token_quota": plan.ai_monthly_token_quota,
            "ai_requests_per_user_per_minute": plan.ai_requests_per_user_per_minute,
            "max_analysis_projects": plan.max_analysis_projects,
            "max_analysis_concurrent_runs": plan.max_analysis_concurrent_runs,
            "max_analysis_schedules": plan.max_analysis_schedules,
            "max_analysis_share_links": plan.max_analysis_share_links,
            "analysis_history_retention_days": plan.analysis_history_retention_days,
        },
    )
    result = _to_plan_detail(plan, tenant_count=tenant_count)
    await session.commit()
    return result


# 不注册为 AI 工具：停用/启用功能套餐属于平台高敏基础设施写操作，按签定表禁止开放给 AI。
async def update_plan_status(
    session: AsyncSession,
    *,
    plan_id: UUID,
    status: PlanStatus,
    actor_account_id: UUID,
    clock: UtcClock = utc_now,
) -> PlanListItem:
    """停用或启用功能套餐（不影响已绑定租户）；若已是目标状态则不做任何变更、不写审计并直接返回当前行。"""
    plan = (
        await session.execute(
            select(Plan)
            .where(Plan.id == plan_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if plan is None:
        raise AppError(ErrorCode.NOT_FOUND, "功能套餐不存在")

    tenant_count = int(
        (await session.execute(select(func.count(Tenant.id)).where(Tenant.plan_id == plan.id))).scalar_one()
    )
    if plan.status is status:
        return _to_plan_list_item(plan, tenant_count=tenant_count)

    previous_status = plan.status
    plan.status = status
    plan.updated_at = read_clock(clock)
    flag_modified(plan, "updated_at")
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        action=AuditAction.PLAN_STATUS_CHANGED,
        target_type="plan",
        target_id=plan.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "code": plan.code,
            "from_status": previous_status.value,
            "to_status": status.value,
        },
    )
    result = _to_plan_list_item(plan, tenant_count=tenant_count)
    await session.commit()
    return result


# 不注册为 AI 工具：供下游租户管理模块在开通与改套餐事务内校验目标套餐存在且启用，非 AI 能力。
async def get_enabled_plan(
    session: AsyncSession,
    plan_id: UUID,
    *,
    for_share: bool = False,
    field_loc: Sequence[str | int] = ("body", "plan_id"),
) -> Plan:
    """供下游 tenants 模块调用：校验目标功能套餐存在且处于启用状态（可选 FOR SHARE 防止并发停用）。"""
    stmt = select(Plan).where(Plan.id == plan_id).execution_options(populate_existing=True)
    if for_share:
        stmt = stmt.with_for_update(read=True)
    plan = (await session.execute(stmt)).scalar_one_or_none()
    if plan is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "所选功能套餐不存在",
            detail={
                "fields": [
                    {
                        "loc": list(field_loc),
                        "code": "plan_not_found",
                        "message": "所选功能套餐不存在",
                    }
                ]
            },
        )
    if plan.status is not PlanStatus.ENABLED:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "所选功能套餐已停用，请选择其他启用中的套餐",
            detail={
                "fields": [
                    {
                        "loc": list(field_loc),
                        "code": "plan_disabled",
                        "message": "所选功能套餐已停用",
                    }
                ]
            },
        )
    return plan


__all__ = [
    "create_plan",
    "get_enabled_plan",
    "get_plan",
    "list_plan_permission_options",
    "list_plans",
    "update_plan",
    "update_plan_status",
]
