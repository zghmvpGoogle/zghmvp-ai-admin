"""分析项目成员协作与数据集五级授权策略服务（P1-04 / #311，ADR 0024 第二节）。

不注册为 AI 工具：分析项目归属、成员角色变更与五级数据授权策略属于高风险治理写操作，仅由租户授权管理入口调用。
"""

from collections.abc import Sequence
from decimal import Decimal
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.budget import read_month_budget_usage_map, reset_project_budget_warning_if_raised
from app.ai.quota import shanghai_month_start
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_project_access,
    list_accessible_project_ids,
    parse_business_key_group,
)
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    DATA_SOURCE_MANAGE,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisProject,
    AnalysisProjectMember,
    AnalysisProjectRole,
    AnalysisProjectStatus,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantGranteeType
from app.modules.analysis import quotas_service
from app.modules.analysis import schemas as dto
from app.modules.analysis.validation import all_columns_for_definition, has_permission, require_permission


async def _resolve_grantee_names(
    ctx: TenantContext,
    db: AsyncSession,
    entries: Sequence[tuple[str, UUID]],
) -> tuple[dict[UUID, str], dict[UUID, str]]:
    emp_ids = [gid for gt, gid in entries if gt == ObjectGrantGranteeType.EMPLOYEE.value]
    dept_ids = [gid for gt, gid in entries if gt == ObjectGrantGranteeType.DEPARTMENT.value]
    employees: dict[UUID, str] = {}
    departments: dict[UUID, str] = {}
    if emp_ids:
        employees = dict(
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
    if dept_ids:
        departments = dict(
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
    return employees, departments


async def _validate_grantees_exist(
    db: AsyncSession,
    grantees: Sequence[tuple[ObjectGrantGranteeType, UUID]],
) -> None:
    emp_ids = {gid for gt, gid in grantees if gt is ObjectGrantGranteeType.EMPLOYEE}
    dept_ids = {gid for gt, gid in grantees if gt is ObjectGrantGranteeType.DEPARTMENT}
    if emp_ids:
        found_emps = set(
            (
                await db.scalars(
                    sa.select(Employee.id).where(
                        Employee.id.in_(emp_ids),
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).all()
        )
        if found_emps != emp_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "被授权员工不存在或非有效成员")
    if dept_ids:
        found_depts = set((await db.scalars(sa.select(Department.id).where(Department.id.in_(dept_ids)))).all())
        if found_depts != dept_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "被授权部门不存在")


async def _project_members_items(
    ctx: TenantContext,
    db: AsyncSession,
    project_id: UUID,
) -> list[dto.AnalysisProjectMemberItem]:
    rows = (
        await db.scalars(
            sa.select(AnalysisProjectMember)
            .where(AnalysisProjectMember.project_id == project_id)
            .order_by(AnalysisProjectMember.granted_at.asc(), AnalysisProjectMember.id.asc())
        )
    ).all()
    employees, departments = await _resolve_grantee_names(ctx, db, [(r.grantee_type, r.grantee_id) for r in rows])
    return [
        dto.AnalysisProjectMemberItem(
            grantee_type=ObjectGrantGranteeType(r.grantee_type),
            grantee_id=r.grantee_id,
            include_descendants=r.include_descendants,
            role=AnalysisProjectRole(r.role),
            display_name=(employees if r.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value else departments).get(
                r.grantee_id, "不可见"
            ),
        )
        for r in rows
    ]


async def list_projects(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
) -> dto.AnalysisProjectList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    accessible_ids = await list_accessible_project_ids(db, ctx=ctx)
    items: list[dto.AnalysisProjectItem] = []
    if accessible_ids:
        rows = (
            await db.scalars(
                sa.select(AnalysisProject)
                .where(AnalysisProject.id.in_(accessible_ids))
                .order_by(AnalysisProject.updated_at.desc(), AnalysisProject.id.asc())
            )
        ).all()
        usage_map = await read_month_budget_usage_map(
            db,
            scope_type="project",
            scope_ids=[proj.id for proj in rows],
            month_start=shanghai_month_start(),
        )
        for proj in rows:
            access = await evaluate_project_access(db, ctx=ctx, project_id=proj.id)
            if not access.can_read or access.role is None:
                continue
            members = await _project_members_items(ctx, db, proj.id) if access.can_manage_members else []
            items.append(
                dto.AnalysisProjectItem(
                    id=proj.id,
                    name=proj.name,
                    description=proj.description,
                    status=AnalysisProjectStatus(proj.status),
                    monthly_budget_cny=proj.monthly_budget_cny,
                    current_month_used_cost_cny=usage_map.get(proj.id, Decimal("0")),
                    version=proj.version,
                    my_role=access.role,
                    can_edit=access.can_edit_assets,
                    can_manage_members=access.can_manage_members,
                    members=members,
                    created_at=proj.created_at,
                    updated_at=proj.updated_at,
                )
            )
    return dto.AnalysisProjectList(items=items, can_create=has_permission(ctx, ANALYSIS_CANVAS_MANAGE))


async def get_project(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    project_id: UUID,
) -> dto.AnalysisProjectItem:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    proj = await db.get(AnalysisProject, project_id)
    if proj is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    access = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
    if not access.can_read or access.role is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    members = await _project_members_items(ctx, db, proj.id)
    usage_map = await read_month_budget_usage_map(
        db,
        scope_type="project",
        scope_ids=[proj.id],
        month_start=shanghai_month_start(),
    )
    return dto.AnalysisProjectItem(
        id=proj.id,
        name=proj.name,
        description=proj.description,
        status=AnalysisProjectStatus(proj.status),
        monthly_budget_cny=proj.monthly_budget_cny,
        current_month_used_cost_cny=usage_map.get(proj.id, Decimal("0")),
        version=proj.version,
        my_role=access.role,
        can_edit=access.can_edit_assets,
        can_manage_members=access.can_manage_members,
        members=members,
        created_at=proj.created_at,
        updated_at=proj.updated_at,
    )


async def create_project(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.AnalysisProjectCreate,
    clock: UtcClock,
) -> dto.AnalysisProjectChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    await quotas_service.enforce_analysis_project_quota(db, platform, ctx.tenant_id)
    now = read_clock(clock)
    deduped_keys = {(m.grantee_type, m.grantee_id) for m in payload.members}
    if len(deduped_keys) != len(payload.members):
        raise AppError(ErrorCode.VALIDATION_FAILED, "项目成员存在重复条目")
    await _validate_grantees_exist(db, [(m.grantee_type, m.grantee_id) for m in payload.members])

    project = AnalysisProject(
        id=uuid4(),
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        owner_employee_id=ctx.employee_id,
        status=AnalysisProjectStatus.ACTIVE.value,
        monthly_budget_cny=payload.monthly_budget_cny,
        version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(project)
    await db.flush()

    has_owner_entry = False
    for member in payload.members:
        if member.grantee_type is ObjectGrantGranteeType.EMPLOYEE and member.grantee_id == ctx.employee_id:
            if member.role is not AnalysisProjectRole.OWNER:
                raise AppError(ErrorCode.VALIDATION_FAILED, "项目负责人必须保留负责人角色")
            has_owner_entry = True
        db.add(
            AnalysisProjectMember(
                id=uuid4(),
                project_id=project.id,
                grantee_type=member.grantee_type.value,
                grantee_id=member.grantee_id,
                include_descendants=(
                    member.include_descendants if member.grantee_type is ObjectGrantGranteeType.DEPARTMENT else False
                ),
                role=member.role.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=now,
            )
        )
    if not has_owner_entry:
        db.add(
            AnalysisProjectMember(
                id=uuid4(),
                project_id=project.id,
                grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                grantee_id=ctx.employee_id,
                include_descendants=False,
                role=AnalysisProjectRole.OWNER.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=now,
            )
        )
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_PROJECT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("分析项目仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_project",
        target_id=project.id,
        detail={"version": project.version, "status": project.status},
    )
    updated_proj_id = project.id
    updated_proj_version = project.version
    await db.commit()
    from app.modules.analysis.crdt_service import notify_canvas_crdt_recheck

    await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return dto.AnalysisProjectChange(id=updated_proj_id, version=updated_proj_version)


async def update_project(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    project_id: UUID,
    payload: dto.AnalysisProjectUpdate,
    clock: UtcClock,
) -> dto.AnalysisProjectChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    project = await db.get(AnalysisProject, project_id, with_for_update=True)
    if project is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    access = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    if access.role is not AnalysisProjectRole.OWNER:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅项目负责人可修改项目配置")
    if project.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析项目已变更，请刷新后重试")

    now = read_clock(clock)
    if payload.name is not None:
        project.name = payload.name.strip()
    if payload.description is not None:
        project.description = payload.description.strip() or None
    if payload.status is not None:
        if project.status != AnalysisProjectStatus.ACTIVE.value and payload.status is AnalysisProjectStatus.ACTIVE:
            await quotas_service.enforce_analysis_project_quota(db, platform, ctx.tenant_id)
        project.status = payload.status.value
    if "monthly_budget_cny" in payload.model_fields_set:
        old_budget = project.monthly_budget_cny
        project.monthly_budget_cny = payload.monthly_budget_cny
        await reset_project_budget_warning_if_raised(
            db,
            project_id=project.id,
            old_cap=old_budget,
            new_cap=payload.monthly_budget_cny,
            now=now,
        )
    project.version += 1
    project.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_PROJECT_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("分析项目仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_project",
        target_id=project.id,
        detail={"version": project.version, "status": project.status},
    )
    updated_proj_id = project.id
    updated_proj_version = project.version
    await db.commit()
    from app.modules.analysis.crdt_service import notify_canvas_crdt_recheck

    await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return dto.AnalysisProjectChange(id=updated_proj_id, version=updated_proj_version)


async def replace_project_members(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    project_id: UUID,
    payload: dto.AnalysisProjectMembersReplace,
    clock: UtcClock,
) -> dto.AnalysisProjectChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    project = await db.get(AnalysisProject, project_id, with_for_update=True)
    if project is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    access = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    if not access.can_manage_members:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅活跃项目负责人可管理成员")
    if project.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析项目已变更，请刷新后重试")

    keys = {(m.grantee_type, m.grantee_id) for m in payload.members}
    if len(keys) != len(payload.members):
        raise AppError(ErrorCode.VALIDATION_FAILED, "项目成员存在重复条目")
    await _validate_grantees_exist(db, [(m.grantee_type, m.grantee_id) for m in payload.members])

    now = read_clock(clock)
    await db.execute(sa.delete(AnalysisProjectMember).where(AnalysisProjectMember.project_id == project_id))
    await db.flush()

    has_owner = False
    for member in payload.members:
        if member.grantee_type is ObjectGrantGranteeType.EMPLOYEE and member.grantee_id == project.owner_employee_id:
            if member.role is not AnalysisProjectRole.OWNER:
                raise AppError(ErrorCode.VALIDATION_FAILED, "不能降低项目负责人的负责人角色")
            has_owner = True
        db.add(
            AnalysisProjectMember(
                id=uuid4(),
                project_id=project.id,
                grantee_type=member.grantee_type.value,
                grantee_id=member.grantee_id,
                include_descendants=(
                    member.include_descendants if member.grantee_type is ObjectGrantGranteeType.DEPARTMENT else False
                ),
                role=member.role.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=now,
            )
        )
    if not has_owner:
        db.add(
            AnalysisProjectMember(
                id=uuid4(),
                project_id=project.id,
                grantee_type=ObjectGrantGranteeType.EMPLOYEE.value,
                grantee_id=project.owner_employee_id,
                include_descendants=False,
                role=AnalysisProjectRole.OWNER.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=now,
            )
        )

    project.version += 1
    project.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_PROJECT_MEMBER_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("分析项目仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_project",
        target_id=project.id,
        detail={"member_count": len(payload.members) + (0 if has_owner else 1)},
    )
    updated_proj_id = project.id
    updated_proj_version = project.version
    await db.commit()
    from app.modules.analysis.crdt_service import notify_canvas_crdt_recheck

    await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return dto.AnalysisProjectChange(id=updated_proj_id, version=updated_proj_version)


async def list_dataset_policies(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
) -> dto.DatasetPolicyList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_DATASET_MANAGE)
    dataset = await db.get(AnalysisDataset, dataset_id)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    if (
        dataset.project_id is None
        and definition.kind in {"file", "derived"}
        and dataset.owner_employee_id != ctx.employee_id
    ):
        # BL-056：非所有者不得仅凭 ANALYSIS_DATASET_MANAGE 查看他人私有独立文件集/派生集的策略配置。
        from app.auth.analysis_access import evaluate_dataset_access

        read_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="read",
            all_columns=all_columns_for_definition(definition),
        )
        if not read_access.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅所有者可查看或维护私有独立数据集的授权策略")
    if (definition.external is not None or dataset.source_id is not None) and not has_permission(
        ctx, DATA_SOURCE_MANAGE
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "查看外部表授权策略需要数据源管理权限")

    rows = (
        await db.scalars(
            sa.select(AnalysisDatasetPolicy)
            .where(AnalysisDatasetPolicy.dataset_id == dataset_id)
            .order_by(AnalysisDatasetPolicy.granted_at.asc(), AnalysisDatasetPolicy.id.asc())
        )
    ).all()
    employees, departments = await _resolve_grantee_names(ctx, db, [(r.grantee_type, r.grantee_id) for r in rows])

    ops_adapter = TypeAdapter(list[dto.AnalysisOperation])
    items = [
        dto.DatasetPolicyItem(
            id=row.id,
            project_id=row.project_id,
            grantee_type=ObjectGrantGranteeType(row.grantee_type),
            grantee_id=row.grantee_id,
            include_descendants=row.include_descendants,
            effect=DatasetPolicyEffect(row.effect),
            row_scope_mode=DatasetRowScopeMode(row.row_scope_mode),
            row_scope_config=dto.DatasetRowScopeConfigInput.model_validate(row.row_scope_config or {}),
            field_policies={k: FieldPolicyLevel(v) for k, v in (row.field_policies or {}).items()},
            allowed_operations=ops_adapter.validate_python(row.allowed_operations or []),
            model_access_level=DatasetModelAccessLevel(row.model_access_level),
            display_name=(employees if row.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value else departments).get(
                row.grantee_id, "不可见"
            ),
            granted_at=row.granted_at,
        )
        for row in rows
    ]
    return dto.DatasetPolicyList(
        dataset_id=dataset.id,
        version=dataset.version,
        project_id=dataset.project_id,
        scope_migration_status=DatasetScopeMigrationStatus(dataset.scope_migration_status),
        items=items,
    )


async def replace_dataset_policies(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    payload: dto.DatasetPolicyReplace,
    clock: UtcClock,
) -> dto.DatasetChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    dataset = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if dataset is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    if dataset.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=dataset.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许修改数据集策略")
    definition = dto.DatasetDefinition.model_validate(dataset.definition)
    if (
        dataset.project_id is None
        and definition.kind in {"file", "derived"}
        and dataset.owner_employee_id != ctx.employee_id
    ):
        # BL-056：严禁普通管理码持有人通过改策略为自己授权从而绕过他人私有独立文件集/派生集边界。
        from app.auth.analysis_access import evaluate_dataset_access

        read_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=dataset,
            target_project_id=None,
            required_operation="read",
            all_columns=all_columns_for_definition(definition),
        )
        if not read_access.allowed:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅所有者可修改私有独立数据集的授权策略")
    if dataset.version != payload.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集已变更，请刷新后重试")

    if (definition.external is not None or dataset.source_id is not None) and not has_permission(
        ctx, DATA_SOURCE_MANAGE
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "配置外部表授权策略需要数据源管理权限")
    is_org_or_person = definition.kind in ("employees", "departments") or bool(
        definition.external and definition.external.person_related
    )
    has_no_dept_column = definition.kind in {"file", "derived"} or bool(
        definition.external and not definition.external.person_related and not definition.external.department_id_column
    )
    known_columns = set(all_columns_for_definition(definition))

    # 校验策略唯一键、项目存在性、主体存在性、业务限行配置与涉人/组织保护红线
    seen_keys: set[tuple[UUID | None, ObjectGrantGranteeType, UUID, DatasetPolicyEffect]] = set()
    ref_project_ids: set[UUID] = set()
    for policy in payload.policies:
        key = (policy.project_id, policy.grantee_type, policy.grantee_id, policy.effect)
        if key in seen_keys:
            raise AppError(ErrorCode.VALIDATION_FAILED, "存在重复的数据集策略条目")
        seen_keys.add(key)
        if policy.project_id is not None:
            ref_project_ids.add(policy.project_id)
        if (
            is_org_or_person
            and policy.effect is DatasetPolicyEffect.ALLOW
            and policy.row_scope_mode
            in {
                DatasetRowScopeMode.ALL_ROWS,
                DatasetRowScopeMode.BUSINESS_KEY,
            }
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "涉人或内部组织数据集必须维持逐部门域保护，禁止放宽为整表或业务键范围",
            )
        if has_no_dept_column and policy.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "无内部部门列的数据集不支持部门域限行，请使用整表或业务键限行策略",
            )
        raw_cfg = policy.row_scope_config.model_dump(mode="json", exclude_none=True)
        if policy.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
            grp = parse_business_key_group(raw_cfg)
            if grp is None:
                raise AppError(ErrorCode.VALIDATION_FAILED, "业务键限行配置无效")
            if any(flt.column not in known_columns for flt in grp.filters):
                raise AppError(ErrorCode.VALIDATION_FAILED, "业务键限行引用了数据集未声明的列")
        if (
            policy.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN
            and policy.row_scope_config.department_ids is not None
            and not [str(v) for v in policy.row_scope_config.department_ids if str(v).strip()]
        ):
            raise AppError(ErrorCode.VALIDATION_FAILED, "部门域限行配置的部门列表不能为空")
        if (
            policy.row_scope_mode is DatasetRowScopeMode.DEPARTMENT_DOMAIN
            and definition.external is not None
            and policy.row_scope_config.column is not None
            and policy.row_scope_config.column != definition.external.department_id_column
        ):
            raise AppError(ErrorCode.VALIDATION_FAILED, "部门域限行列必须与数据集声明的部门映射列一致")
        if policy.field_policies and not set(policy.field_policies).issubset(known_columns):
            raise AppError(ErrorCode.VALIDATION_FAILED, "字段策略引用了数据集未声明的列")

    if ref_project_ids:
        found_projects = set(
            (await db.scalars(sa.select(AnalysisProject.id).where(AnalysisProject.id.in_(ref_project_ids)))).all()
        )
        if found_projects != ref_project_ids:
            raise AppError(ErrorCode.VALIDATION_FAILED, "策略引用的分析项目不存在")

    await _validate_grantees_exist(db, [(p.grantee_type, p.grantee_id) for p in payload.policies])

    now = read_clock(clock)
    await db.execute(sa.delete(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id == dataset_id))
    await db.flush()

    has_valid_allow = False
    for policy in payload.policies:
        if policy.effect is DatasetPolicyEffect.ALLOW and policy.row_scope_mode is not DatasetRowScopeMode.NONE:
            has_valid_allow = True
        db.add(
            AnalysisDatasetPolicy(
                id=uuid4(),
                dataset_id=dataset.id,
                project_id=policy.project_id,
                grantee_type=policy.grantee_type.value,
                grantee_id=policy.grantee_id,
                include_descendants=(
                    policy.include_descendants if policy.grantee_type is ObjectGrantGranteeType.DEPARTMENT else False
                ),
                effect=policy.effect.value,
                row_scope_mode=policy.row_scope_mode.value,
                row_scope_config=policy.row_scope_config.model_dump(mode="json", exclude_none=True),
                field_policies={col: lvl.value for col, lvl in policy.field_policies.items()},
                allowed_operations=list(dict.fromkeys(policy.allowed_operations)),
                model_access_level=policy.model_access_level.value,
                granted_by_employee_id=ctx.employee_id,
                granted_at=now,
            )
        )

    if dataset.scope_migration_status == DatasetScopeMigrationStatus.PENDING_MANUAL_REVIEW.value:
        if has_valid_allow:
            dataset.scope_migration_status = DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value
    elif dataset.scope_migration_status == DatasetScopeMigrationStatus.NOT_APPLICABLE.value:
        # 一旦显式切入五级策略管理，即使清空全部策略也不得静默回退到旧对象授权。
        dataset.scope_migration_status = DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value
    dataset.version += 1
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_DATASET_POLICY_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("数据集策略仅供员工管理"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dataset",
        target_id=dataset.id,
        detail={"policy_count": len(payload.policies), "migration_status": dataset.scope_migration_status},
    )
    updated_ds_id = dataset.id
    await db.commit()
    from app.modules.analysis.crdt_service import notify_canvas_crdt_recheck

    await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return dto.DatasetChange(id=updated_ds_id)
