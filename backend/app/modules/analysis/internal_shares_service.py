"""分析资产（画布 / 多画布仪表盘 / 协作分析报告）细粒度内部分享管理服务（Q47 / BL-020）。

不注册为 AI 工具：内部分享直接变更业务资产访问与再分享边界，仅面向显式租户管理接口。

严格安全红线：
1. 资产内部分享仅控制资产本身操作能力（查看/交互/运行/编辑/导出/再次分享），绝不转授任何底层数据访问权限；
2. 非所有者再次分享者严格受本人有效能力上限约束：禁止为本人或本人所属部门/角色/项目新增或修改授权，
   禁止授予超出自身能力上限的开关，禁止篡改或删除他人授予条目；
3. 所有写入强制走 P→T 写守卫、目标资产行锁与乐观锁（expected_version），并落库 AUTHORIZATION 审计。
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_shares import (
    AssetCapabilities,
    AssetShareSpec,
    SubjectMemberships,
    list_asset_shares,
    load_subject_memberships,
    replace_asset_shares,
    validate_reshare_mutation,
)
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ORG_DEPARTMENT_READ,
    ROLE_ROLE_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisAssetShare,
    AnalysisCanvas,
    AnalysisDashboard,
    AnalysisProject,
    AnalysisReport,
    AnalysisShareAssetType,
    AnalysisShareGranteeType,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import Role
from app.modules.analysis import dashboards_service, reports_service
from app.modules.analysis import phase4_shares_schemas as dto
from app.modules.analysis.validation import (
    authorized_dependencies,
    canvas_access,
    has_permission,
    require_permission,
)

_ASSET_NOT_FOUND_LABELS: dict[AnalysisShareAssetType, str] = {
    AnalysisShareAssetType.CANVAS: "画布不可用",
    AnalysisShareAssetType.DASHBOARD: "分析仪表盘不存在",
    AnalysisShareAssetType.REPORT: "分析报告不存在",
}


def _require_share_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析资产内部分享仅供本租户员工使用")
    account_id = ctx.require_human_account_id("分析资产内部分享仅供员工使用")
    return account_id, ctx.employee_id


async def _load_asset_and_caps(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    for_update: bool,
) -> tuple[AnalysisCanvas | AnalysisDashboard | AnalysisReport, str, AssetCapabilities]:
    if asset_type is AnalysisShareAssetType.CANVAS:
        row = await db.get(AnalysisCanvas, asset_id, with_for_update=for_update)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
        caps = await canvas_access(ctx, db, row)
        return row, row.name, caps
    if asset_type is AnalysisShareAssetType.DASHBOARD:
        row = await db.get(AnalysisDashboard, asset_id, with_for_update=for_update)
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
        caps = await dashboards_service.evaluate_dashboard_capabilities(ctx, db, row)
        return row, row.name, caps
    row = await db.get(AnalysisReport, asset_id, with_for_update=for_update)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
    caps = await reports_service.evaluate_report_capabilities(ctx, db, row)
    return row, row.title, caps


async def _validate_share_grantees_exist(
    db: AsyncSession,
    specs: Sequence[AssetShareSpec],
) -> None:
    emp_ids = {s.grantee_id for s in specs if s.grantee_type is AnalysisShareGranteeType.EMPLOYEE}
    dept_ids = {s.grantee_id for s in specs if s.grantee_type is AnalysisShareGranteeType.DEPARTMENT}
    role_ids = {s.grantee_id for s in specs if s.grantee_type is AnalysisShareGranteeType.ROLE}
    proj_ids = {s.grantee_id for s in specs if s.grantee_type is AnalysisShareGranteeType.PROJECT}

    if emp_ids:
        found = set(
            (
                await db.scalars(
                    sa.select(Employee.id).where(
                        Employee.id.in_(emp_ids),
                        Employee.employee_type != EmployeeType.SERVICE,
                    )
                )
            ).all()
        )
        if found != emp_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的受权员工不存在或不可授权")

    if dept_ids:
        found = set((await db.scalars(sa.select(Department.id).where(Department.id.in_(dept_ids)))).all())
        if found != dept_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的受权部门不存在")

    if role_ids:
        found = set((await db.scalars(sa.select(Role.id).where(Role.id.in_(role_ids)))).all())
        if found != role_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的受权角色不存在")

    if proj_ids:
        found = set((await db.scalars(sa.select(AnalysisProject.id).where(AnalysisProject.id.in_(proj_ids)))).all())
        if found != proj_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "指定的受权分析项目不存在")


async def _resolve_share_display_names(
    ctx: TenantContext,
    db: AsyncSession,
    rows: Sequence[AnalysisAssetShare],
    *,
    memberships: SubjectMemberships,
) -> tuple[dict[tuple[str, UUID], str], dict[UUID, str]]:
    emp_ids = {r.grantee_id for r in rows if r.grantee_type == AnalysisShareGranteeType.EMPLOYEE.value} | {
        r.granted_by_employee_id for r in rows
    }
    dept_ids = {r.grantee_id for r in rows if r.grantee_type == AnalysisShareGranteeType.DEPARTMENT.value}
    role_ids = {r.grantee_id for r in rows if r.grantee_type == AnalysisShareGranteeType.ROLE.value}
    proj_ids = {r.grantee_id for r in rows if r.grantee_type == AnalysisShareGranteeType.PROJECT.value}

    emp_names: dict[UUID, str] = {}
    if emp_ids:
        emp_names = dict(
            (
                await db.execute(
                    sa.select(Employee.id, Employee.display_name).where(
                        Employee.id.in_(emp_ids),
                        scope_filter_all(
                            ctx,
                            (USER_EMPLOYEE_READ,),
                            domain_column=Employee.primary_department_id,
                            owner_column=Employee.id,
                        ),
                    )
                )
            ).all()
        )
        # 始终允许显示本人姓名
        if ctx.employee_id in emp_ids and ctx.employee_id not in emp_names:
            self_name = await db.scalar(sa.select(Employee.display_name).where(Employee.id == ctx.employee_id))
            if self_name:
                emp_names[ctx.employee_id] = str(self_name)

    dept_names: dict[UUID, str] = {}
    if dept_ids:
        dept_names = dict(
            (
                await db.execute(
                    sa.select(Department.id, Department.name).where(
                        Department.id.in_(dept_ids),
                        scope_filter_all(
                            ctx,
                            (ORG_DEPARTMENT_READ,),
                            domain_column=Department.id,
                            owner_column=sa.null(),
                        ),
                    )
                )
            ).all()
        )

    role_names: dict[UUID, str] = {}
    if role_ids:
        can_read_roles = has_permission(ctx, ROLE_ROLE_READ)
        visible_role_ids = role_ids if can_read_roles else (role_ids & set(memberships.active_role_ids))
        if visible_role_ids:
            role_names = dict(
                (await db.execute(sa.select(Role.id, Role.name).where(Role.id.in_(visible_role_ids)))).all()
            )

    proj_names: dict[UUID, str] = {}
    if proj_ids:
        visible_proj_ids = proj_ids & set(memberships.accessible_project_ids)
        if visible_proj_ids:
            proj_names = dict(
                (
                    await db.execute(
                        sa.select(AnalysisProject.id, AnalysisProject.name).where(
                            AnalysisProject.id.in_(visible_proj_ids)
                        )
                    )
                ).all()
            )

    grantee_names: dict[tuple[str, UUID], str] = {}
    for row in rows:
        key = (row.grantee_type, row.grantee_id)
        if row.grantee_type == AnalysisShareGranteeType.EMPLOYEE.value:
            grantee_names[key] = emp_names.get(row.grantee_id, "不可见用户")
        elif row.grantee_type == AnalysisShareGranteeType.DEPARTMENT.value:
            grantee_names[key] = dept_names.get(row.grantee_id, "不可见部门")
        elif row.grantee_type == AnalysisShareGranteeType.ROLE.value:
            grantee_names[key] = role_names.get(row.grantee_id, "不可见角色")
        else:
            grantee_names[key] = proj_names.get(row.grantee_id, "不可见项目")
    return grantee_names, emp_names


def _build_response(
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    asset_name: str,
    asset_version: int,
    caller_employee_id: UUID,
    caps: AssetCapabilities,
    can_manage_all: bool,
    rows: Sequence[AnalysisAssetShare],
    grantee_names: dict[tuple[str, UUID], str],
    emp_names: dict[UUID, str],
) -> dto.InternalShareListResponse:
    return dto.InternalShareListResponse(
        asset_type=asset_type,
        asset_id=asset_id,
        asset_name=asset_name,
        asset_version=asset_version,
        my_capabilities=dto.InternalShareCapabilitiesView(
            can_view=caps.can_view,
            can_interact=caps.can_interact,
            can_run=caps.can_run,
            can_edit=caps.can_edit,
            can_export=caps.can_export,
            can_reshare=caps.can_reshare,
            is_owner=caps.is_owner,
            via_manage_permission=caps.via_manage_permission,
            can_manage_all_entries=can_manage_all,
        ),
        items=[
            dto.InternalShareEntryItem(
                id=row.id,
                grantee_type=AnalysisShareGranteeType(row.grantee_type),
                grantee_id=row.grantee_id,
                display_name=grantee_names.get((row.grantee_type, row.grantee_id), "不可见主体"),
                include_descendants=row.include_descendants,
                can_view=row.can_view,
                can_interact=row.can_interact,
                can_run=row.can_run,
                can_edit=row.can_edit,
                can_export=row.can_export,
                can_reshare=row.can_reshare,
                granted_by_employee_id=row.granted_by_employee_id,
                granted_by_display_name=emp_names.get(row.granted_by_employee_id, "不可见成员"),
                granted_at=row.granted_at,
                updated_at=row.updated_at,
                can_modify=can_manage_all or row.granted_by_employee_id == caller_employee_id,
            )
            for row in rows
        ],
    )


async def list_internal_shares(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    clock: UtcClock,
) -> dto.InternalShareListResponse:
    """查询指定画布/仪表盘/报告的内部分享条目与当前操作者能力上限（仅所有者、管理员或获授再次分享权者可见）。"""
    _account_id, employee_id = _require_share_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    asset, asset_name, caps = await _load_asset_and_caps(
        ctx, db, asset_type=asset_type, asset_id=asset_id, for_update=False
    )
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
    if (
        isinstance(asset, AnalysisCanvas)
        and await authorized_dependencies(ctx, db, asset.dataset_ids, project_id=asset.project_id) is None
    ):
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
    if not caps.can_reshare:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号无权查看或管理该资产的内部分享配置",
            detail={"reason": "reshare_denied"},
        )

    now = read_clock(clock)
    memberships = await load_subject_memberships(db, ctx=ctx, now=now)
    rows = await list_asset_shares(db, asset_type=asset_type, asset_id=asset_id)
    grantee_names, emp_names = await _resolve_share_display_names(ctx, db, rows, memberships=memberships)
    can_manage_all = (caps.is_owner or caps.via_manage_permission) and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    if (caps.is_owner or caps.via_manage_permission) and not can_manage_all:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "资产所有者或管理员维护内部分享需要画布管理权限（analysis:canvas:manage）",
            detail={"reason": "canvas_manage_required"},
        )
    return _build_response(
        asset_type=asset_type,
        asset_id=asset_id,
        asset_name=asset_name,
        asset_version=int(asset.version),
        caller_employee_id=employee_id,
        caps=caps,
        can_manage_all=can_manage_all,
        rows=rows,
        grantee_names=grantee_names,
        emp_names=emp_names,
    )


async def replace_internal_shares(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    asset_type: AnalysisShareAssetType,
    asset_id: UUID,
    payload: dto.ReplaceInternalSharesRequest,
    clock: UtcClock,
) -> dto.InternalShareListResponse:
    """更新分析资产细粒度内部分享列表（强制乐观锁、主体存在性校验、防自我提权/间接续权与审计）。"""
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    account_id, employee_id = _require_share_employee(ctx)

    asset, asset_name, caps = await _load_asset_and_caps(
        ctx, db, asset_type=asset_type, asset_id=asset_id, for_update=True
    )
    if not caps.can_view:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_LABELS[asset_type])
    if (
        isinstance(asset, AnalysisCanvas)
        and await authorized_dependencies(ctx, db, asset.dataset_ids, lock=True, project_id=asset.project_id) is None
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    if not caps.can_reshare:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号无权管理或再次分享该资产",
            detail={"reason": "reshare_denied"},
        )
    if int(asset.version) != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "资产版本已变更，请刷新后重试")

    now = read_clock(clock)
    memberships = await load_subject_memberships(db, ctx=ctx, now=now)
    existing_rows = await list_asset_shares(db, asset_type=asset_type, asset_id=asset_id)
    can_manage_all = (caps.is_owner or caps.via_manage_permission) and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    if (caps.is_owner or caps.via_manage_permission) and not can_manage_all:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "资产所有者或管理员维护内部分享需要画布管理权限（analysis:canvas:manage）",
            detail={"reason": "canvas_manage_required"},
        )

    incoming_specs = [
        AssetShareSpec(
            grantee_type=item.grantee_type,
            grantee_id=item.grantee_id,
            include_descendants=item.include_descendants,
            can_view=item.can_view,
            can_interact=item.can_interact,
            can_run=item.can_run,
            can_edit=item.can_edit,
            can_export=item.can_export,
            can_reshare=item.can_reshare,
        )
        for item in payload.items
    ]
    validated_specs = validate_reshare_mutation(
        caller_employee_id=employee_id,
        caller_caps=caps,
        caller_memberships=memberships,
        can_manage_all_entries=can_manage_all,
        existing_rows=existing_rows,
        incoming_specs=incoming_specs,
    )
    await _validate_share_grantees_exist(db, validated_specs)

    saved_rows = await replace_asset_shares(
        db,
        asset_type=asset_type,
        asset_id=asset_id,
        shares=validated_specs,
        granted_by_employee_id=employee_id,
        now=now,
    )
    asset.version = int(asset.version) + 1
    asset.updated_at = now
    await db.flush()

    grantee_types_summary = ",".join(sorted({s.grantee_type.value for s in validated_specs}))
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_INTERNAL_SHARE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type=f"analysis_{asset_type.value}",
        target_id=asset_id,
        detail={
            "asset_type": asset_type.value,
            "asset_id": str(asset_id),
            "share_count": len(saved_rows),
            "grantee_types": grantee_types_summary,
        },
    )
    grantee_names, emp_names = await _resolve_share_display_names(ctx, db, saved_rows, memberships=memberships)
    new_version = int(asset.version)
    await db.commit()
    if asset_type is AnalysisShareAssetType.CANVAS:
        from app.modules.analysis.crdt_service import notify_canvas_crdt_recheck

        await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id, canvas_id=asset_id)
    return _build_response(
        asset_type=asset_type,
        asset_id=asset_id,
        asset_name=asset_name,
        asset_version=new_version,
        caller_employee_id=employee_id,
        caps=caps,
        can_manage_all=can_manage_all,
        rows=saved_rows,
        grantee_names=grantee_names,
        emp_names=emp_names,
    )


__all__ = [
    "list_internal_shares",
    "replace_internal_shares",
]
