"""数据集管理涉及授权及原始映射，不注册为 AI 工具。分析问答只可使用保护后的统计。"""

from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock
from app.auth.object_access import (
    ObjectGrantSpec,
    check_object_access,
    delete_object_grants,
    list_object_grants,
    replace_object_grants,
)
from app.auth.permissions import (
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ASSESSMENT_DATA_SOURCE_MANAGE,
    ASSESSMENT_RESULT_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_MAX_ROWS_KEY,
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_MIN_GROUP_SIZE_KEY,
    ANALYSIS_THREADS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
)
from app.core.config_store import get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisDataset
from app.db.tenant.assessments import AssessmentResult, AssessmentRunBatch, AssessmentRunBatchStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.engine.analytics.sandbox import Limits, View
from app.modules.analysis.schemas import (
    Classification,
    DatasetChange,
    DatasetDefinition,
    DatasetGrant,
    DatasetItem,
    DatasetList,
    DatasetRename,
    DatasetSave,
    ExternalBinding,
)
from app.modules.data_sources.service import extract_analysis_columns

_KIND = ObjectGrantObjectType.ANALYSIS_DATASET
_READ = {
    "results": ASSESSMENT_RESULT_READ,
    "metrics": ASSESSMENT_RESULT_READ,
    "employees": USER_EMPLOYEE_READ,
    "departments": ORG_DEPARTMENT_READ,
    "external": ANALYSIS_DATASET_READ,
}
# 人员键只用于去重，姓名、工号、联系方式等均不进入可选字段。
_FIELDS: dict[str, dict[str, Classification]] = {
    "results": {"department_name": "dimension", "assessment_month": "dimension", "total_score": "measure"},
    "metrics": {
        "department_name": "dimension",
        "assessment_month": "dimension",
        "metric_code": "dimension",
        "final_metric_score": "measure",
    },
    "employees": {"department_name": "dimension"},
    "departments": {"name": "dimension"},
}


def _check(ctx: TenantContext, permission: str) -> bool:
    return not ctx.is_support_session and ctx.grants.has_permission_anywhere(permission)


async def _audit(ctx: TenantContext, db: AsyncSession, action: TenantAuditAction, target: UUID | None) -> None:
    await write_tenant_audit(
        db,
        action=action,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("数据集仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dataset",
        target_id=target,
    )
    await db.commit()


async def list_datasets(ctx: TenantContext, db: AsyncSession, platform: AsyncSession) -> DatasetList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    if not _check(ctx, ANALYSIS_DATASET_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看数据集")
    manage = _check(ctx, ANALYSIS_DATASET_MANAGE)
    items = []
    for row in await db.scalars(sa.select(AnalysisDataset).order_by(AnalysisDataset.name, AnalysisDataset.id)):
        access = await check_object_access(
            db,
            ctx=ctx,
            object_type=_KIND,
            object_id=row.id,
            owner_employee_id=row.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        if not access.can_read:
            continue
        definition = DatasetDefinition.model_validate(row.definition)
        if not _check(ctx, _READ[definition.kind]):
            continue
        binding = definition.external
        management = None
        if manage and (not binding or _check(ctx, ASSESSMENT_DATA_SOURCE_MANAGE)):
            grants = await list_object_grants(db, object_type=_KIND, object_id=row.id)
            management = DatasetSave(
                id=row.id,
                name=row.name,
                definition=definition,
                version=row.version,
                grants=[DatasetGrant.model_validate(g) for g in grants],
            )
        items.append(
            DatasetItem(
                id=row.id,
                version=row.version,
                name=row.name,
                kind=definition.kind,
                columns=binding.columns if binding else _FIELDS[definition.kind],
                can_edit=access.can_edit,
                management=management,
            )
        )
    result = DatasetList(items=items, can_manage=manage)
    # 结束只读快照，再在同一租户会话单独提交审计。
    await db.rollback()
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_READ, None)
    return result


def _validate_keys(frame: pl.DataFrame, column: str, allowed: list[str]) -> None:
    keys = frame[column].cast(pl.String)
    if keys.null_count() or keys.str.strip_chars().eq("").any() or not keys.is_in(allowed).all():
        raise AppError(ErrorCode.VALIDATION_FAILED, "存在无法映射的部门或工号，请核对整张表")


def _limits(ctx: TenantContext) -> Limits:
    def integer(key: str) -> int:
        value = get_tenant_config_value(key, ctx.tenant_id)
        if type(value) is not int:
            raise RuntimeError(f"分析配置 {key} 无效")
        return value

    return Limits(
        threshold=integer(ANALYSIS_MIN_GROUP_SIZE_KEY),
        memory_mb=integer(ANALYSIS_MEMORY_MB_KEY),
        threads=integer(ANALYSIS_THREADS_KEY),
        timeout_seconds=integer(ANALYSIS_TIMEOUT_SECONDS_KEY),
        max_rows=integer(ANALYSIS_MAX_ROWS_KEY),
    )


async def _external(
    ctx: TenantContext, db: AsyncSession, binding: ExternalBinding, box: SecretBox, settings: Settings
) -> pl.DataFrame:
    """建集及执行共用整表核验，在同一份数据上完成范围裁剪，映射键不对外显示。"""
    dept = binding.department_id_column
    emp = binding.employee_no_column
    timeout = int(_limits(ctx).timeout_seconds)
    frame = await extract_analysis_columns(
        db,
        tenant_id=ctx.tenant_id,
        source_id=binding.source_id,
        secret_box=box,
        settings=settings,
        table=binding.table,
        columns=[*binding.columns, *(k for k in (dept, emp) if k)],
        timeout=timeout,
    )
    for col, kind in binding.columns.items():
        if kind == "measure" and not frame.schema[col].is_numeric():
            raise AppError(ErrorCode.VALIDATION_FAILED, "度量必须为数值列")
    if emp:
        members = sa.select(Employee.employee_no).where(
            Employee.employee_no.is_not(None),
            Employee.employee_type == EmployeeType.MEMBER.value,
            Employee.primary_department_id.is_not(None),
        )
        _validate_keys(frame, emp, [str(n) for n in await db.scalars(members)])
        if not dept:
            permitted = members.where(
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, USER_EMPLOYEE_READ),
                    domain_column=Employee.primary_department_id,
                    owner_column=Employee.id,
                )
            )
            return frame.filter(pl.col(emp).cast(pl.String).is_in(list(await db.scalars(permitted))))
    if not dept:
        raise AppError(ErrorCode.VALIDATION_FAILED, "缺少部门映射")
    departments = sa.select(sa.cast(Department.id, sa.String))
    _validate_keys(frame, dept, [str(n) for n in await db.scalars(departments)])
    visible = departments.where(
        scope_filter_all(
            ctx, (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ), domain_column=Department.id, owner_column=sa.null()
        )
    )
    return frame.filter(pl.col(dept).cast(pl.String).is_in(list(await db.scalars(visible))))


async def _locked(db: AsyncSession, dataset_id: UUID, ctx: TenantContext) -> AnalysisDataset:
    row = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    access = await check_object_access(
        db,
        ctx=ctx,
        object_type=_KIND,
        object_id=row.id,
        owner_employee_id=row.owner_employee_id,
        manage_permission=ANALYSIS_DATASET_MANAGE,
    )
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    if not access.can_edit or not _check(ctx, _READ[DatasetDefinition.model_validate(row.definition).kind]):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改数据集")
    return row


def _check_version(row: AnalysisDataset, version: int | None) -> None:
    if version != row.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集已变更，请刷新后重试")


async def _validate_grants(db: AsyncSession, grants: list[DatasetGrant]) -> None:
    employees = {g.grantee_id for g in grants if g.grantee_type == "employee"}
    departments = {g.grantee_id for g in grants if g.grantee_type == "department"}
    if (
        len(employees) + len(departments) != len(grants)
        or any(g.include_descendants and g.grantee_type == "employee" for g in grants)
        or employees
        != set(
            await db.scalars(
                sa.select(Employee.id).where(
                    Employee.id.in_(employees), Employee.employee_type == EmployeeType.MEMBER.value
                )
            )
        )
        or departments != set(await db.scalars(sa.select(Department.id).where(Department.id.in_(departments))))
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "请检查协作者是否有效或重复")


async def save(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: DatasetSave,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> DatasetChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    definition = payload.definition
    if not _check(ctx, _READ[definition.kind]):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问底层业务视图")
    if payload.id:
        row = await _locked(db, payload.id, ctx)
        _check_version(row, payload.version)
        row.version += 1
    else:
        if payload.version is not None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "新数据集不应指定版本")
        row = AnalysisDataset(id=uuid4(), owner_employee_id=ctx.employee_id)
    binding = definition.external
    if (binding or row.source_id) and not _check(ctx, ASSESSMENT_DATA_SOURCE_MANAGE):
        raise AppError(ErrorCode.PERMISSION_DENIED, "外表配置需要数据源管理权限")
    await _validate_grants(db, payload.grants)
    if binding:
        await _external(ctx, db, binding, box, settings)
    row.name = payload.name
    row.source_id = binding.source_id if binding else None
    row.definition = definition.model_dump(mode="json")
    db.add(row)
    await db.flush()
    await replace_object_grants(
        db,
        object_type=_KIND,
        object_id=row.id,
        grants=[ObjectGrantSpec(**g.model_dump()) for g in payload.grants],
        granted_by_employee_id=ctx.employee_id,
        now=read_clock(clock),
    )
    result = DatasetChange(id=row.id)
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_WRITE, row.id)
    return result


async def change(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    version: int,
    rename: DatasetRename | None,
    clock: UtcClock,
) -> DatasetChange:
    permission = ANALYSIS_DATASET_READ if rename else ANALYSIS_DATASET_MANAGE
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=permission, clock=clock)).ctx
    row = await _locked(db, dataset_id, ctx)
    _check_version(row, version)
    if rename:
        row.name = rename.name
        row.version += 1
    else:
        if row.source_id and not _check(ctx, ASSESSMENT_DATA_SOURCE_MANAGE):
            raise AppError(ErrorCode.PERMISSION_DENIED, "删除外表需要数据源管理权限")
        await delete_object_grants(db, object_type=_KIND, object_id=row.id)
        await db.delete(row)
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_WRITE, dataset_id)
    return DatasetChange(id=dataset_id)


def _input(
    ctx: TenantContext, frame: pl.DataFrame, fields: dict[str, Classification], key: str | None
) -> tuple[View, Limits]:
    measures = frozenset(k for k, v in fields.items() if v == "measure")
    # 固定分区由定义决定，调用者无法用两套相邻的分区反推小组。
    dimension = next((k for k in fields if k not in measures), None)
    return View("dataset", frame, measures, dimension, key), _limits(ctx)


async def load_authorized_view(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, dataset_id: UUID, box: SecretBox, settings: Settings
) -> tuple[View, Limits]:
    """在本次只读快照内加载聚合输入及内部人员键。返回值禁止直接暴露给客户端或模型。"""
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    row = await db.get(AnalysisDataset, dataset_id)
    if row is None or not _check(ctx, ANALYSIS_DATASET_READ):
        raise AppError(ErrorCode.NOT_FOUND, "数据集不可用")
    access = await check_object_access(
        db,
        ctx=ctx,
        object_type=_KIND,
        object_id=row.id,
        owner_employee_id=row.owner_employee_id,
        manage_permission=ANALYSIS_DATASET_MANAGE,
    )
    definition = DatasetDefinition.model_validate(row.definition)
    kind = definition.kind
    if not access.can_read or not _check(ctx, _READ[kind]):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问该数据集")
    if binding := definition.external:
        frame = await _external(ctx, db, binding, box, settings)
        fields = list(binding.columns)
        if binding.employee_no_column:
            fields.append(binding.employee_no_column)
        return _input(ctx, frame.select(fields), binding.columns, binding.employee_no_column)

    permissions = (ANALYSIS_DATASET_READ, _READ[kind])
    if kind == "departments":
        stmt = sa.select(Department.name).where(
            scope_filter_all(ctx, permissions, domain_column=Department.id, owner_column=sa.null())
        )
    elif kind == "employees":
        stmt = (
            sa.select(sa.cast(Employee.id, sa.String).label("person_key"), Department.name.label("department_name"))
            .join(Department, Employee.primary_department_id == Department.id)
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                scope_filter_all(
                    ctx, permissions, domain_column=Employee.primary_department_id, owner_column=Employee.id
                ),
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
            )
        )
    else:
        stmt = (
            sa.select(
                sa.cast(AssessmentResult.employee_id, sa.String).label("person_key"),
                AssessmentResult.department_name,
                AssessmentResult.assessment_month,
            )
            .join(AssessmentRunBatch, AssessmentRunBatch.id == AssessmentResult.batch_id)
            .where(
                AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                AssessmentRunBatch.is_current.is_(True),
                scope_filter_all(
                    ctx, permissions, domain_column=AssessmentResult.department_id, owner_column=sa.null()
                ),
            )
        )
        if kind == "metrics":
            metric = sa.func.jsonb_array_elements(AssessmentResult.metric_details).table_valued("value").lateral()
            stmt = stmt.join(metric, sa.true()).add_columns(
                metric.c.value.op("->>")("metric_code").label("metric_code"),
                sa.cast(metric.c.value.op("->>")("final_metric_score"), sa.Float).label("final_metric_score"),
            )
        else:
            stmt = stmt.add_columns(AssessmentResult.total_score)
    result = await db.execute(stmt)
    frame = pl.DataFrame(result.all(), schema=list(result.keys()), orient="row")
    return _input(ctx, frame, _FIELDS[kind], None if kind == "departments" else "person_key")
