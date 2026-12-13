"""数据集管理涉及授权及原始映射，不注册为 AI 工具。分析问答只可使用保护后的统计。"""

import asyncio
import re
from contextlib import nullcontext
from time import monotonic
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.analysis import AnalysisTurn, Catalog, Dataset, Facts
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.object_access import (
    ObjectAccessResult,
    ObjectGrantSpec,
    check_object_access,
    delete_object_grants,
    list_object_grants,
    replace_object_grants,
)
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    DATA_SOURCE_MANAGE,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    ANALYSIS_MAX_ROWS_KEY,
    ANALYSIS_MEMORY_MB_KEY,
    ANALYSIS_MIN_GROUP_SIZE_KEY,
    ANALYSIS_PER_TENANT_KEY,
    ANALYSIS_PER_USER_KEY,
    ANALYSIS_SOURCE_MAX_ROWS_KEY,
    ANALYSIS_THREADS_KEY,
    ANALYSIS_TIMEOUT_SECONDS_KEY,
)
from app.core.config_store import get_active_config_store, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import AnalysisCanvas, AnalysisDataset, AnalysisDraft, CanvasDataset
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.engine.analytics.combine import CombinationError
from app.engine.analytics.execution import Execution, lineage
from app.engine.analytics.facts import RunFacts
from app.engine.analytics.graph import Issue, PlanGraph
from app.engine.analytics.isolated_plan import Progress, run
from app.engine.analytics.isolation import IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.nodes import ChartNode, DatasetNode, Node, PythonNode, SqlNode, registry
from app.engine.analytics.plan import Parameter, Plan, State, digest
from app.engine.analytics.python_sandbox import PersonReductionError
from app.engine.analytics.sandbox import DEPARTMENT_KEY, DEPARTMENT_MATCH, DEPARTMENT_NAME, ROW_DEPARTMENT, Limits, View
from app.modules.analysis import evidence, runs
from app.modules.analysis import proposal_service as proposals
from app.modules.analysis import schemas as dto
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
    "employees": USER_EMPLOYEE_READ,
    "departments": ORG_DEPARTMENT_READ,
    "external": ANALYSIS_DATASET_READ,
}
# 人员键只用于去重，姓名、工号、联系方式等均不进入可选字段。
_FIELDS: dict[str, dict[str, Classification]] = {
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


async def grant_names(
    ctx: TenantContext, db: AsyncSession, kind: ObjectGrantObjectType, identifier: UUID
) -> list[DatasetGrant]:
    grants = await list_object_grants(db, object_type=kind, object_id=identifier)
    ids = [g.grantee_id for g in grants]
    employees = dict(
        (
            await db.execute(
                sa.select(Employee.id, Employee.display_name).where(
                    Employee.id.in_(ids),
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
    departments = dict(
        (
            await db.execute(
                sa.select(Department.id, Department.name).where(
                    Department.id.in_(ids),
                    scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
                )
            )
        ).all()
    )
    return [
        DatasetGrant.model_validate(g).model_copy(
            update={
                "display_name": (employees if g.grantee_type == "employee" else departments).get(g.grantee_id, "不可见")
            }
        )
        for g in grants
    ]


def _readable(ctx: TenantContext, definition: DatasetDefinition) -> bool:
    if not _check(ctx, _READ[definition.kind]):
        return False
    if definition.kind == "employees" and not _check(ctx, ORG_DEPARTMENT_READ):
        return False
    if binding := definition.external:
        if binding.employee_no_column and not _check(ctx, USER_EMPLOYEE_READ):
            return False
        if not _check(ctx, ORG_DEPARTMENT_READ):
            return False
    return True


def _external_fields(binding: ExternalBinding) -> dict[str, Classification]:
    if not binding.person_related:
        return binding.columns
    # 部门取自系统主部门，不信任外表自报的部门名称或其他维度。
    return {**{k: v for k, v in binding.columns.items() if v == "measure"}, "department_name": "dimension"}


def _dimensions(fields: dict[str, Classification]) -> list[str]:
    return [k for k, v in fields.items() if v == "dimension"]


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
        if not _readable(ctx, definition):
            continue
        binding = definition.external
        management = None
        if manage and (not binding or _check(ctx, DATA_SOURCE_MANAGE)):
            grants = await grant_names(ctx, db, _KIND, row.id)
            management = DatasetSave(
                id=row.id,
                name=row.name,
                definition=definition,
                version=row.version,
                grants=grants,
            )
        fields = _external_fields(binding) if binding else _FIELDS[definition.kind]
        person = binding.person_related if binding else definition.kind != "departments"
        items.append(
            DatasetItem(
                id=row.id,
                version=row.version,
                name=row.name,
                kind=definition.kind,
                columns=fields,
                group_by=_dimensions(fields),
                person_related=person,
                filterable=[] if person else list(fields),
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


def _integer(ctx: TenantContext, key: str) -> int:
    value = get_tenant_config_value(key, ctx.tenant_id)
    if type(value) is not int:
        raise RuntimeError(f"分析配置 {key} 无效")
    return value


def _limits(ctx: TenantContext) -> Limits:
    def integer(key: str) -> int:
        return _integer(ctx, key)

    return Limits(
        threshold=integer(ANALYSIS_MIN_GROUP_SIZE_KEY),
        memory_mb=integer(ANALYSIS_MEMORY_MB_KEY),
        threads=integer(ANALYSIS_THREADS_KEY),
        timeout_seconds=integer(ANALYSIS_TIMEOUT_SECONDS_KEY),
        max_rows=integer(ANALYSIS_MAX_ROWS_KEY),
        source_max_rows=integer(ANALYSIS_SOURCE_MAX_ROWS_KEY),
        per_user=integer(ANALYSIS_PER_USER_KEY),
        per_tenant=integer(ANALYSIS_PER_TENANT_KEY),
    )


async def _with_department_labels(ctx: TenantContext, db: AsyncSession, frame: pl.DataFrame) -> pl.DataFrame:
    """只在获授权的部门和上级间判重，短码只取决于部门编号，分区不依赖展示名。"""
    if frame.is_empty():
        return frame.with_columns(pl.lit(None, dtype=pl.String).alias(k) for k in (DEPARTMENT_NAME, DEPARTMENT_MATCH))
    visible = (
        sa.select(Department.id, Department.name, Department.parent_id)
        .where(scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()))
        .cte()
    )
    parent = visible.alias("parent")
    unique = sa.func.count().over(partition_by=visible.c.name) == 1
    qualified = visible.c.name + "（" + parent.c.name + "）"
    labels = (
        sa.select(
            visible.c.id,
            visible.c.name,
            unique.label("plain"),
            parent.c.id.is_not(None).label("parent_visible"),
            sa.case((unique, visible.c.name), else_=sa.func.coalesce(qualified, visible.c.name)).label("label"),
        )
        .outerjoin(parent, visible.c.parent_id == parent.c.id)
        .cte()
    )
    counted = sa.select(labels, sa.func.count().over(partition_by=labels.c.label).label("copies")).cte()
    key = sa.cast(counted.c.id, sa.String)
    suffix = sa.func.left(sa.func.encode(sa.func.sha256(sa.cast(key, sa.LargeBinary)), "hex"), 6)
    label = sa.case(
        (counted.c.plain | (counted.c.parent_visible & (counted.c.copies == 1)), counted.c.label),
        else_=counted.c.label + " · " + suffix,
    )
    rows = await db.execute(sa.select(key, label, counted.c.name))
    lookup = pl.DataFrame(
        rows.all(), schema=dict.fromkeys((DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH), pl.String), orient="row"
    )
    try:
        return frame.join(lookup, on=DEPARTMENT_KEY, how="left", validate="m:1")
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "部门编号与展示名称映射无效") from exc


async def _external(
    ctx: TenantContext,
    db: AsyncSession,
    binding: ExternalBinding,
    box: SecretBox,
    settings: Settings,
    execution_permissions: tuple[str, ...] = (),
    *,
    structure_only: bool = False,
) -> tuple[pl.DataFrame, frozenset[str]]:
    """建集及执行共用整表核验，在同一份数据上完成范围裁剪，映射键不对外显示。"""
    dept = binding.department_id_column
    emp = binding.employee_no_column
    if emp and (
        DEPARTMENT_KEY in (emp, dept)
        or binding.columns.get(DEPARTMENT_KEY) == "measure"
        or DEPARTMENT_NAME in (emp, dept)
        or binding.columns.get(DEPARTMENT_NAME) == "measure"
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "涉人外表字段与系统部门列冲突")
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
        max_rows=_integer(ctx, ANALYSIS_SOURCE_MAX_ROWS_KEY),
        schema_only=structure_only,
    )
    for col, kind in binding.columns.items():
        if kind == "measure" and not frame.schema[col].is_numeric():
            raise AppError(ErrorCode.VALIDATION_FAILED, "度量必须为数值列")
    if emp:
        frame = frame.drop([k for k in (DEPARTMENT_KEY, DEPARTMENT_NAME) if k in frame.columns])
    if structure_only:
        return (
            frame.with_columns(
                pl.lit(None, dtype=pl.String).alias(k) for k in (DEPARTMENT_KEY, DEPARTMENT_NAME, DEPARTMENT_MATCH)
            )
            if emp
            else frame.with_columns(pl.lit(None, dtype=pl.String).alias(ROW_DEPARTMENT))
        ), frozenset()
    if emp:
        members = sa.select(Employee.employee_no).where(
            Employee.employee_no.is_not(None),
            Employee.employee_type == EmployeeType.MEMBER.value,
            Employee.primary_department_id.is_not(None),
        )
        _validate_keys(frame, emp, [str(n) for n in await db.scalars(members)])
        if dept:
            pairs = await db.execute(members.add_columns(sa.cast(Employee.primary_department_id, sa.String)))
            mapping = dict(pairs.all())
            expected = frame[emp].cast(pl.String).replace_strict(mapping, return_dtype=pl.String)
            if not expected.eq_missing(frame[dept].cast(pl.String)).all():
                raise AppError(ErrorCode.VALIDATION_FAILED, "工号对应的主部门与部门列不一致")
        permitted = (
            members.add_columns(sa.cast(Employee.primary_department_id, sa.String))
            .join(Department, Employee.primary_department_id == Department.id)
            .where(
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, USER_EMPLOYEE_READ, *execution_permissions),
                    domain_column=Employee.primary_department_id,
                    owner_column=Employee.id,
                ),
            )
        )
        keys = dict((await db.execute(permitted)).all())
        employee_no = pl.col(emp).cast(pl.String)
        frame = frame.filter(employee_no.is_in(list(keys)))
        if dept:
            # 部门列已与主部门逐行核对，沿用部门映射时的逐域交集。
            visible = sa.select(sa.cast(Department.id, sa.String)).where(
                scope_filter_all(
                    ctx,
                    (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *execution_permissions),
                    domain_column=Department.id,
                    owner_column=sa.null(),
                )
            )
            frame = frame.filter(pl.col(dept).cast(pl.String).is_in(list(await db.scalars(visible))))
        frame = frame.with_columns(employee_no.replace_strict(keys, return_dtype=pl.String).alias(DEPARTMENT_KEY))
        return await _with_department_labels(ctx, db, frame), frozenset(keys.values())
    if not dept:
        raise AppError(ErrorCode.VALIDATION_FAILED, "缺少部门映射")
    departments = sa.select(sa.cast(Department.id, sa.String))
    _validate_keys(frame, dept, [str(n) for n in await db.scalars(departments)])
    visible = departments.where(
        scope_filter_all(
            ctx,
            (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, *execution_permissions),
            domain_column=Department.id,
            owner_column=sa.null(),
        )
    )
    allowed = frozenset(str(key) for key in await db.scalars(visible))
    department = pl.col(dept).cast(pl.String)
    return frame.lazy().filter(department.is_in(list(allowed))).with_columns(
        department.alias(ROW_DEPARTMENT)
    ).collect(), allowed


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
    if not access.can_edit or not _readable(ctx, DatasetDefinition.model_validate(row.definition)):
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
    if not _readable(ctx, definition):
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
    if (binding or row.source_id) and not _check(ctx, DATA_SOURCE_MANAGE):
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
        grants=[ObjectGrantSpec(**g.model_dump(exclude={"display_name"})) for g in payload.grants],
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
        if row.source_id and not _check(ctx, DATA_SOURCE_MANAGE):
            raise AppError(ErrorCode.PERMISSION_DENIED, "删除外表需要数据源管理权限")
        if await db.scalar(sa.select(CanvasDataset.canvas_id).where(CanvasDataset.dataset_id == dataset_id).limit(1)):
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先解除画布对数据集的引用")
        await delete_object_grants(db, object_type=_KIND, object_id=row.id)
        await db.delete(row)
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_WRITE, dataset_id)
    return DatasetChange(id=dataset_id)


def _input(
    ctx: TenantContext,
    frame: pl.DataFrame,
    fields: dict[str, Classification],
    key: str | None,
    allowed: frozenset[str],
) -> tuple[View, Limits]:
    measures = frozenset(k for k, v in fields.items() if v == "measure")
    # 固定分区由定义决定，调用者无法用两套相邻的分区反推小组。
    try:
        return View(
            "dataset",
            frame,
            measures,
            tuple(_dimensions(fields)),
            key,
            ctx.tenant_id,
            DEPARTMENT_KEY if key else ROW_DEPARTMENT,
            allowed,
        ), _limits(ctx)
    except ValueError as exc:
        # View 的校验错误只含固定描述，不包含列值。
        raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
    except pl.exceptions.PolarsError as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "数据集列结构或类型无效") from exc


async def load_authorized_view(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    box: SecretBox,
    settings: Settings,
    execution_permissions: tuple[str, ...] = (),
) -> tuple[View, Limits]:
    """在本次只读快照内加载聚合输入及内部人员键。返回值禁止直接暴露给客户端或模型。"""
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    return await _load(ctx, db, dataset_id, box, settings, execution_permissions)


async def _load(
    ctx: TenantContext,
    db: AsyncSession,
    dataset_id: UUID,
    box: SecretBox,
    settings: Settings,
    execution_permissions: tuple[str, ...],
    *,
    structure_only: bool = False,
) -> tuple[View, Limits]:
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
    if not access.can_read or not _readable(ctx, definition):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问该数据集")
    if binding := definition.external:
        frame, allowed = await _external(
            ctx, db, binding, box, settings, execution_permissions, structure_only=structure_only
        )
        external_fields = _external_fields(binding)
        fields = list(external_fields)
        if binding.employee_no_column:
            fields.extend([binding.employee_no_column, DEPARTMENT_KEY, DEPARTMENT_MATCH])
        else:
            fields.append(ROW_DEPARTMENT)
        return _input(ctx, frame.select(fields), external_fields, binding.employee_no_column, allowed)

    if structure_only:
        schema = {k: pl.Float64 if v == "measure" else pl.String for k, v in _FIELDS[kind].items()}
        key = None if kind == "departments" else "person_key"
        if key:
            schema[key] = pl.String
            schema[DEPARTMENT_KEY] = pl.String
            schema[DEPARTMENT_MATCH] = pl.String
        else:
            schema[ROW_DEPARTMENT] = pl.String
        return _input(ctx, pl.DataFrame(schema=schema), _FIELDS[kind], key, frozenset())

    permissions = (ANALYSIS_DATASET_READ, _READ[kind], *execution_permissions)
    if kind == "departments":
        stmt = sa.select(Department.name, sa.cast(Department.id, sa.String).label(ROW_DEPARTMENT)).where(
            scope_filter_all(ctx, permissions, domain_column=Department.id, owner_column=sa.null())
        )
    else:
        stmt = (
            sa.select(
                sa.cast(Employee.id, sa.String).label("person_key"),
                sa.cast(Department.id, sa.String).label(DEPARTMENT_KEY),
            )
            .join(Department, Employee.primary_department_id == Department.id)
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                scope_filter_all(
                    ctx, permissions, domain_column=Employee.primary_department_id, owner_column=Employee.id
                ),
                scope_filter_all(ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()),
            )
        )
    cap = _limits(ctx).source_max_rows
    result = await db.execute(stmt.limit(cap + 1))
    frame = pl.DataFrame(result.all(), schema=list(result.keys()), orient="row")
    if frame.height > cap:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析输入超过行数上限")
    if not frame.height:
        frame = frame.cast({k: (pl.Float64 if _FIELDS[kind].get(k) == "measure" else pl.String) for k in frame.columns})
    if kind == "employees":
        frame = await _with_department_labels(ctx, db, frame)
    person = kind == "employees"
    allowed = frozenset(frame[DEPARTMENT_KEY if person else ROW_DEPARTMENT].unique().to_list())
    return _input(ctx, frame, _FIELDS[kind], "person_key" if person else None, allowed)


# 画布定义含代码和协作者，不能作为通用助手工具注册。分析场景仅可使用结构化操作。
_CANVAS = ObjectGrantObjectType.ANALYSIS_CANVAS


def _require(ctx: TenantContext, permission: str) -> None:
    if not _check(ctx, permission):
        raise AppError(ErrorCode.PERMISSION_DENIED, "缺少分析操作权限")


async def _access(ctx: TenantContext, db: AsyncSession, row: AnalysisCanvas) -> ObjectAccessResult:
    return await check_object_access(
        db, ctx=ctx, object_type=_CANVAS, object_id=row.id, owner_employee_id=row.created_by
    )


async def _dependencies(
    ctx: TenantContext, db: AsyncSession, ids: set[UUID], *, lock: bool = False
) -> dict[UUID, bool]:
    """全部授权后返回逐源涉人标记。读依赖共享锁，数据集改删仍取排他锁。"""
    if lock:
        await db.execute(
            sa.select(AnalysisDataset.id)
            .where(AnalysisDataset.id.in_(ids))
            .order_by(AnalysisDataset.id)
            .with_for_update(read=True)
        )
    personal = {}
    for identifier in sorted(ids):
        definition = await _dependency(ctx, db, identifier)
        if definition is None:
            return {}
        personal[identifier] = (
            definition.external.person_related if definition.external else definition.kind == "employees"
        )
    return personal


async def _sources(
    ctx: TenantContext,
    db: AsyncSession,
    ids: set[UUID],
    box: SecretBox,
    settings: Settings,
    *,
    structure_only: bool,
    executing: bool,
) -> dict[UUID, View]:
    # 授权始终核对全图，实际读取按执行范围去重。
    permissions = (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE) if executing else (ANALYSIS_CANVAS_READ,)
    views = {}
    for identifier in sorted(ids):
        views[identifier], _ = await _load(
            ctx, db, identifier, box, settings, permissions, structure_only=structure_only
        )
    return views


def _audit_ids(ids: set[UUID]) -> str:
    return ",".join(str(identifier) for identifier in sorted(ids))


async def _dependency(ctx: TenantContext, db: AsyncSession, identifier: UUID) -> DatasetDefinition | None:
    dataset = await db.get(AnalysisDataset, identifier)
    if not dataset or not _check(ctx, ANALYSIS_DATASET_READ):
        return None
    definition = DatasetDefinition.model_validate(dataset.definition)
    if (
        _readable(ctx, definition)
        and (
            await check_object_access(
                db,
                ctx=ctx,
                object_type=_KIND,
                object_id=identifier,
                owner_employee_id=dataset.owner_employee_id,
                manage_permission=ANALYSIS_DATASET_MANAGE,
            )
        ).can_read
    ):
        return definition
    return None


async def analysis_snapshot(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    *,
    token: str | None = None,
    box: SecretBox | None = None,
    clock: UtcClock = utc_now,
) -> tuple[Catalog, evidence.Receipt | None]:
    # 仅供分析会话门禁调用。工具不可指定对象、版本、凭据或运行参数。
    ctx.require_human_account_id()
    if ctx.is_service_account or ctx.is_support_session or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅限本租户员工使用分析对话")
    for permission in (AI_ASSISTANT_USE, ANALYSIS_CANVAS_READ, ANALYSIS_DATASET_READ):
        _require(ctx, permission)
    canvas = None
    plan = None
    if canvas_id is not None:
        canvas = await db.get(AnalysisCanvas, canvas_id)
        if (
            not canvas
            or not (await _access(ctx, db, canvas)).can_read
            or not await _dependencies(ctx, db, canvas.dataset_ids)
        ):
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        plan = _stored(canvas)
    receipt = None
    if token is not None:
        _require(ctx, ANALYSIS_CANVAS_EXECUTE)
        if canvas is None or box is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行当前画布的汇总节点")
        versions = await _versions(db, canvas.dataset_ids)
        receipt = evidence.open_evidence(
            token,
            box,
            evidence.binding(ctx, canvas.id, canvas.version, versions, _limits(ctx).threshold),
            clock,
        )
    query = sa.select(AnalysisDataset).order_by(AnalysisDataset.id)
    if canvas is not None:
        query = query.where(AnalysisDataset.id.in_(canvas.dataset_ids))
    datasets = []
    for row in await db.scalars(query):
        if canvas is None and not await _dependency(ctx, db, row.id):
            continue
        definition = DatasetDefinition.model_validate(row.definition)
        binding = definition.external
        fields = _external_fields(binding) if binding else _FIELDS[definition.kind]
        datasets.append(
            Dataset(
                code=f"D{len(datasets) + 1}",
                columns={f"F{i}": kind for i, kind in enumerate(fields.values(), 1)},
                protected=binding.person_related if binding else definition.kind == "employees",
            )
        )
        if len(datasets) == 99:
            break
    refs = {node.id: f"N{i}" for i, node in enumerate(plan.nodes, 1)} if plan else {}
    return Catalog.model_validate(
        {
            "datasets": tuple(datasets),
            "types": tuple(s.type for s in node_types(ctx).items),
            "nodes": {refs[n.id]: n.type for n in plan.nodes} if plan else {},
            "edges": tuple((refs[e.source], refs[e.target]) for e in plan.edges) if plan else (),
        }
    ), receipt


async def describe_analysis(turn: AnalysisTurn | None) -> Catalog:
    if turn is None or turn.intent == "facts":
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可读取结构")
    await turn.check()
    return turn.catalog


async def read_analysis_facts(turn: AnalysisTurn | None) -> Facts:
    if turn is None or turn.intent != "facts" or turn.facts is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可读取汇总")
    await turn.check()
    return turn.facts


NODE_TYPES_EXAMPLE = dto.NodeTypes(items=registry.specs(manage=True, author=True))


def node_types(ctx: TenantContext) -> dto.NodeTypes:
    # 目录含表单模板和代码样例，仅供画布使用。分析 AI 单独投影允许外发的元数据。
    _require(ctx, ANALYSIS_CANVAS_READ)
    return dto.NodeTypes(
        items=registry.specs(manage=_check(ctx, ANALYSIS_CANVAS_MANAGE), author=_check(ctx, ANALYSIS_PYTHON_AUTHOR))
    )


async def canvases(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, identifier: UUID | None = None
) -> dto.CanvasList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    _require(ctx, ANALYSIS_CANVAS_READ)
    stmt = sa.select(AnalysisCanvas).order_by(AnalysisCanvas.updated_at.desc())
    if identifier:
        stmt = stmt.where(AnalysisCanvas.id == identifier)
    items = []
    for row in await db.scalars(stmt):
        access = await _access(ctx, db, row)
        if not access.can_read or not await _dependencies(ctx, db, row.dataset_ids):
            continue
        items.append(
            dto.CanvasItem.model_validate(
                {
                    "id": row.id,
                    "name": row.name,
                    "version": row.version,
                    "definition": _stored(row),
                    "is_recipe": row.is_recipe,
                    "parameters": row.parameters,
                    "updated_at": row.updated_at,
                    "confirmations": row.confirmations,
                    "python_provenance": row.python_provenance,
                    "can_edit": access.can_edit and _check(ctx, ANALYSIS_CANVAS_MANAGE),
                    "is_owner": access.is_owner,
                    "grants": await grant_names(ctx, db, _CANVAS, row.id) if access.is_owner else [],
                }
            )
        )
    if identifier and not items:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    return dto.CanvasList(items=items)


async def get_canvas(ctx: TenantContext, db: AsyncSession, platform: AsyncSession, identifier: UUID) -> dto.CanvasItem:
    result = await canvases(ctx, db, platform, identifier)
    return result.items[0]


async def _canvas(
    ctx: TenantContext,
    db: AsyncSession,
    identifier: UUID,
    version: int | None,
    *,
    write: bool = False,
    owner: bool = False,
) -> AnalysisCanvas:
    _require(ctx, ANALYSIS_CANVAS_READ)
    row = await db.get(AnalysisCanvas, identifier, with_for_update=write)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await _access(ctx, db, row)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    if (write and not access.can_edit) or (owner and not access.is_owner):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改画布")
    if row.version != version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "画布已变更，请刷新后重试")
    return row


def _invalid(issues: list[Issue]) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        PersonReductionError.message
        if any(issue.code == PersonReductionError.code for issue in issues)
        else "画布校验失败，请检查标记的节点、端口或字段",
        detail={"issues": [i.model_dump(mode="json") for i in issues]},
    )


def _stored(row: AnalysisCanvas) -> Plan:
    try:
        plan = Plan.model_validate(row.definition)
        if not plan.dataset_ids or plan.dataset_ids != row.dataset_ids:
            raise ValueError("数据集依赖不一致")
        return plan
    except ValueError as exc:
        raise _invalid([Issue(code="invalid_definition")]) from exc


def _lineage(plan: Plan, parameters: list[Parameter], node_id: str) -> str:
    try:
        return lineage(plan, parameters, node_id)
    except ValueError as exc:
        raise _invalid([Issue(code="invalid_definition", node_id=node_id)]) from exc


def _stamp(ctx: TenantContext, node: PythonNode, version: int, clock: UtcClock) -> dict[str, object]:
    _require(ctx, ANALYSIS_PYTHON_AUTHOR)
    return dto.Stamp(
        version=version,
        confirmed_code_sha256=digest(node.config.code),
        confirmed_by=ctx.employee_id,
        confirmed_at=read_clock(clock),
    ).model_dump(mode="json")


async def _finish(
    ctx: TenantContext, db: AsyncSession, row: AnalysisCanvas, confirmed: PythonNode | None = None
) -> dto.CanvasChange:
    change = dto.CanvasChange(id=row.id, version=row.version)
    await db.flush()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_CANVAS_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("画布仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_canvas",
        target_id=row.id,
        detail={
            "dataset_ids": _audit_ids(row.dataset_ids),
            "version": row.version,
            **({"node_id": confirmed.id, "sha256": digest(confirmed.config.code)} if confirmed else {}),
        },
    )
    await db.commit()
    return change


def _check_constants(plan: Plan, parameters: list[Parameter], name: str = "") -> None:
    definition = plan.model_dump_json(exclude={"nodes": {"__all__": {"config": {"dataset_id"}}}})
    if any(re.search(r"[0-9]{7,}|@", value) for value in (name, definition, *(p.name for p in parameters))):
        raise AppError(ErrorCode.VALIDATION_FAILED, "画布不得嵌入个人信息常量")


def _pending_sql(plan: Plan, original: Plan | None, known: set[str]) -> list[str]:
    previous = {n.id: n for n in original.nodes if isinstance(n, SqlNode)} if original else {}
    pending = []
    for node in plan.nodes:
        if not isinstance(node, SqlNode):
            continue
        before = previous.get(node.id)
        if before != node and (
            node.id in known
            or node.config.code_source == "ai_draft"
            or (before and before.config.code_source == "ai_draft")
        ):
            pending.append(node.id)
    return pending


async def save_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.CanvasSave,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.CanvasChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    _require(ctx, ANALYSIS_CANVAS_READ)
    plan = payload.definition
    graph = PlanGraph(plan)
    if graph.issues:
        raise _invalid(graph.issues)
    _check_constants(plan, payload.parameters, payload.name)
    if payload.parameters and not payload.is_recipe:
        raise AppError(ErrorCode.VALIDATION_FAILED, "只有配方可声明参数")
    proposal = await proposals.lock_for_save(ctx, db, payload.proposal_id) if payload.proposal_id else None
    old = {}
    original = None
    if payload.id:
        row = await _canvas(ctx, db, payload.id, payload.version, write=True)
        original = _stored(row)
        old = {n.id: n for n in original.nodes if isinstance(n, PythonNode)}
        row.version += 1
    else:
        if payload.version is not None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "新画布不应指定版本")
        row = AnalysisCanvas(id=uuid4(), version=1, created_by=ctx.employee_id, confirmations={}, dependencies=[])
    if not await _dependencies(ctx, db, row.dataset_ids | plan.dataset_ids, lock=True):
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    confirmations = {}
    provenance = {}
    known = await proposals.known_drafts(ctx, db, plan)
    pending_sql = _pending_sql(plan, original, known)
    if old:
        _require(ctx, ANALYSIS_PYTHON_AUTHOR)
    drafts = {
        digest(n.config.code)
        for n in old.values()
        if n.config.code_source == "ai_draft" and n.id not in row.confirmations
    }
    drafts.update(
        digest(n.config.code)
        for n in plan.nodes
        if isinstance(n, PythonNode) and n.config.code_source == "ai_draft" and old.get(n.id) != n
    )
    for node in plan.nodes:
        if isinstance(node, SqlNode) and node.id in pending_sql:
            if payload.sql_confirmations.get(node.id) != digest(node.config.sql):
                raise AppError(ErrorCode.VALIDATION_FAILED, "请先核对并确认 SQL 草稿")
            node.config.code_source = "ai_draft"
        if isinstance(node, PythonNode):
            _require(ctx, ANALYSIS_PYTHON_AUTHOR)
            previous = old.get(node.id)
            if previous != node and node.id in known and node.config.code_source != "ai_draft":
                raise AppError(ErrorCode.VALIDATION_FAILED, "请保留 AI 起草的 Python 来源并另行确认")
            provenance[node.id] = (
                row.python_provenance[node.id]
                if previous == node
                else dto.PythonProvenance(
                    version=row.version,
                    author_account_id=ctx.require_human_account_id(),
                    code_sha256=digest(node.config.code),
                    origin=node.config.code_source,
                ).model_dump(mode="json")
            )
            if previous and previous.config.code_source == "ai_draft" and node.config.code_source != "ai_draft":
                raise AppError(ErrorCode.VALIDATION_FAILED, "不能更改草稿来源")
            if node.config.code_source == "user" and previous is None:
                if digest(node.config.code) in drafts:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "请先显式确认相同代码的 Python 草稿")
                confirmations[node.id] = _stamp(ctx, node, row.version, clock)
            elif (
                previous == node
                and node.id in row.confirmations
                and original is not None
                and _lineage(original, [Parameter.model_validate(p) for p in row.parameters], node.id)
                == _lineage(plan, payload.parameters, node.id)
            ):
                confirmations[node.id] = row.confirmations[node.id]
    views = await _sources(ctx, db, plan.dataset_ids, box, settings, structure_only=True, executing=False)
    await _evaluate(graph, payload.parameters, None, views, _limits(ctx), True, [])
    if payload.draft_revision:
        await _remove_draft(ctx, db, payload.id, payload.draft_revision)
    row.name = payload.name
    row.dependencies = [CanvasDataset(dataset_id=k) for k in sorted(plan.dataset_ids)]
    row.definition = plan.model_dump(mode="json")
    row.is_recipe = payload.is_recipe
    row.parameters = [p.model_dump(mode="json") for p in payload.parameters]
    row.confirmations = confirmations
    row.python_provenance = provenance
    if payload.proposal_id:
        await proposals.link_save(ctx, db, payload, row, proposal)
    db.add(row)
    return await _finish(ctx, db, row)


async def modify_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    identifier: UUID,
    payload: dto.CanvasVersion,
    clock: UtcClock,
    node_id: str | None = None,
) -> dto.CanvasChange:
    permission = ANALYSIS_PYTHON_AUTHOR if isinstance(payload, dto.Confirmation) else ANALYSIS_CANVAS_MANAGE
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=permission, clock=clock)).ctx
    row = await _canvas(
        ctx, db, identifier, payload.version, write=True, owner=not isinstance(payload, dto.Confirmation)
    )
    plan = _stored(row)
    if not await _dependencies(ctx, db, row.dataset_ids, lock=True):
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    row.version += 1
    if isinstance(payload, dto.Confirmation):
        node = next((n for n in plan.nodes if n.id == node_id), None)
        if not isinstance(node, PythonNode) or digest(node.config.code) != payload.code_sha256:
            raise AppError(ErrorCode.VALIDATION_FAILED, "节点或代码摘要不匹配")
        row.confirmations = {**row.confirmations, node.id: _stamp(ctx, node, row.version, clock)}
        return await _finish(ctx, db, row, node)
    if isinstance(payload, dto.CanvasGrantSave):
        await _validate_grants(db, payload.grants)
        await replace_object_grants(
            db,
            object_type=_CANVAS,
            object_id=row.id,
            grants=[ObjectGrantSpec(**g.model_dump(exclude={"display_name"})) for g in payload.grants],
            granted_by_employee_id=ctx.employee_id,
            now=read_clock(clock),
        )
    else:
        await delete_object_grants(db, object_type=_CANVAS, object_id=row.id)
        await db.delete(row)
    return await _finish(ctx, db, row)


# 个人副本可以包含未完成的表达式，不注册 AI 工具，也不进入共享画布响应。
def _owner(ctx: TenantContext, canvas_id: UUID | None) -> tuple[sa.ColumnElement[bool], ...]:
    _require(ctx, ANALYSIS_CANVAS_READ)
    return (
        AnalysisDraft.account_id == ctx.require_human_account_id(),
        AnalysisDraft.employee_id == ctx.employee_id,
        AnalysisDraft.canvas_id == canvas_id,
    )


async def _base(ctx: TenantContext, db: AsyncSession, payload: dto.DraftContent) -> AnalysisCanvas | None:
    _require(ctx, ANALYSIS_CANVAS_READ)
    _require(ctx, ANALYSIS_CANVAS_MANAGE)
    if not payload.canvas_id:
        return None
    # 草稿按自身修订号并发写入。正式版在核对后变化时，恢复和提交会重新检查基准版本。
    row = await _canvas(ctx, db, payload.canvas_id, payload.version)
    if not (await _access(ctx, db, row)).can_edit or not await _dependencies(ctx, db, _stored(row).dataset_ids):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑这份画布")
    if not _check(ctx, ANALYSIS_PYTHON_AUTHOR) and any(isinstance(n, PythonNode) for n in _stored(row).nodes):
        raise AppError(ErrorCode.PERMISSION_DENIED, "编辑包含 Python 的画布需要分析开发权限")
    return row


async def _versions(db: AsyncSession, ids: set[UUID]) -> dict[UUID, int]:
    rows = await db.execute(sa.select(AnalysisDataset.id, AnalysisDataset.version).where(AnalysisDataset.id.in_(ids)))
    return dict(rows.all())


async def _check_draft_sources(
    ctx: TenantContext, db: AsyncSession, versions: dict[UUID, int], *, lock: bool = False
) -> None:
    ids = set(versions)
    if not ids:
        return
    if not await _dependencies(ctx, db, ids, lock=lock):
        raise AppError(ErrorCode.PERMISSION_DENIED, "草稿数据集不可用")
    if await _versions(db, ids) != versions:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "草稿依赖的数据集已变更，请重新打开")


async def _snapshot(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, tracker: runs.RunTracker | None = None
) -> TenantContext:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    if tracker:
        await tracker.protect_snapshot()
    return await align_read_grants_to_snapshot(ctx, db, platform_session=platform)


async def get_draft(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, canvas_id: UUID | None
) -> dto.DraftResponse:
    ctx = await _snapshot(ctx, db, platform)
    draft = await db.scalar(sa.select(AnalysisDraft).where(*_owner(ctx, canvas_id)))
    if draft is None:
        return dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)
    unavailable = dto.DraftResponse(draft=None, revision=draft.revision, conflict=False, unavailable=True)
    if not _check(ctx, ANALYSIS_CANVAS_MANAGE):
        return unavailable
    payload = dto.DraftContent.model_validate(draft.content)
    conflict = False
    if canvas_id:
        row = await db.get(AnalysisCanvas, canvas_id)
        if (
            row is None
            or not (await _access(ctx, db, row)).can_edit
            or not await _dependencies(ctx, db, _stored(row).dataset_ids)
        ):
            return unavailable
        if not _check(ctx, ANALYSIS_PYTHON_AUTHOR) and any(isinstance(n, PythonNode) for n in _stored(row).nodes):
            return unavailable
        conflict = row.version != payload.version
    if any(node.type == "python" for node in payload.definition.nodes) and not _check(ctx, ANALYSIS_PYTHON_AUTHOR):
        return unavailable
    ids = set(payload.dataset_versions)
    if ids and not await _dependencies(ctx, db, ids):
        return unavailable
    conflict |= await _versions(db, ids) != payload.dataset_versions
    return dto.DraftResponse(draft=payload, revision=draft.revision, conflict=conflict, unavailable=False)


async def _audit_draft(ctx: TenantContext, db: AsyncSession, action: TenantAuditAction, canvas_id: UUID | None) -> None:
    # 不记录个人副本、修订号和代码。审计与写入共用事务。
    await write_tenant_audit(
        db,
        action=action,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id(),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_draft",
        target_id=canvas_id,
    )


def _draft_conflict() -> AppError:
    return AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "个人草稿已变更，请重新打开")


async def save_draft(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, clock: UtcClock, payload: dto.DraftWrite
) -> dto.DraftResponse:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    await _base(ctx, db, payload)
    for node in payload.definition.nodes:
        if node.type == "python":
            _require(ctx, ANALYSIS_PYTHON_AUTHOR)
    await _check_draft_sources(ctx, db, payload.dataset_versions, lock=True)
    revision = uuid4()
    content = payload.model_dump(mode="json", exclude={"revision"})
    if payload.revision:
        written = await db.scalar(
            sa.update(AnalysisDraft)
            .where(*_owner(ctx, payload.canvas_id), AnalysisDraft.revision == payload.revision)
            .values(content=content, revision=revision)
            .returning(AnalysisDraft.revision)
        )
    else:
        written = await db.scalar(
            insert(AnalysisDraft)
            .values(
                account_id=ctx.require_human_account_id(),
                employee_id=ctx.employee_id,
                canvas_id=payload.canvas_id,
                content=content,
                revision=revision,
            )
            .on_conflict_do_nothing()
            .returning(AnalysisDraft.revision)
        )
    if not written:
        raise _draft_conflict()
    # 一份工作副本从创建至丢弃或提交为一次编辑，自动保存只更新修订号。
    if payload.revision is None:
        await _audit_draft(ctx, db, TenantAuditAction.ANALYSIS_DRAFT_WRITE, payload.canvas_id)
    await db.commit()
    return dto.DraftResponse(
        draft=dto.DraftContent.model_validate(content), revision=revision, conflict=False, unavailable=False
    )


async def _remove_draft(ctx: TenantContext, db: AsyncSession, canvas_id: UUID | None, revision: UUID) -> None:
    removed = await db.scalar(
        sa.delete(AnalysisDraft)
        .where(*_owner(ctx, canvas_id), AnalysisDraft.revision == revision)
        .returning(AnalysisDraft.revision)
    )
    if not removed:
        raise _draft_conflict()


async def discard_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    clock: UtcClock,
    canvas_id: UUID | None,
    revision: UUID,
) -> dto.DraftResponse:
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    await _remove_draft(ctx, db, canvas_id, revision)
    await _audit_draft(ctx, db, TenantAuditAction.ANALYSIS_DRAFT_DISCARD, canvas_id)
    await db.commit()
    return dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)


type _Log = tuple[Node, int, int, bool, bool]


async def _evaluate(
    graph: PlanGraph,
    parameters: list[Parameter],
    request: dto.Run | None,
    views: dict[UUID, View],
    limits: Limits,
    schema_only: bool,
    logs: list[_Log],
    *,
    execution: Execution | None = None,
    tracker: runs.RunTracker | None = None,
    issues: list[Issue] | None = None,
    inference: runs.RunTracker | None = None,
    other_sources: dict[UUID, bool] | None = None,
) -> dto.AnalysisResult:
    target = request.node_id if request else None
    try:
        deadline = monotonic() + limits.timeout_seconds
        await asyncio.to_thread(
            graph.validate,
            views,
            parameters,
            request.parameters if request and not schema_only else None,
            limits,
            other_sources=other_sources,
        )
        if issues is not None and schema_only:
            issues.extend(graph.issues)
        elif graph.issues:
            raise _invalid(graph.issues)
        facts = None if schema_only else RunFacts(graph, limits.threshold)
        outputs: dict[tuple[str, str], State] = {}
        if inference:
            if not schema_only or request is not None:
                raise RuntimeError("隔离结构推导不允许传入运行请求")
            if issues:
                return dto.AnalysisResult(nodes=[])
            job = Job(limits, deadline=deadline)

            def infer(_progress: Progress) -> dict[tuple[str, str], State]:
                return run(
                    job,
                    graph,
                    views,
                    digest(graph.plan.model_dump_json()),
                    None,
                    lambda *_: None,
                    structure_parameters=parameters,
                )

            # 取消时等隔离进程退出再释放名额，不产生业务执行记录。
            outputs = await inference.supervise(job, infer)
        elif not schema_only:
            if execution is None or request is None:
                raise RuntimeError("运行缺少授权输入")
            job = Job(limits, deadline=deadline)

            def work(progress: Progress) -> dict[tuple[str, str], State]:
                return run(job, graph, views, execution.scope, request.port, progress)

            outputs = await tracker.supervise(job, work) if tracker else await asyncio.to_thread(work, lambda *_: None)
        results = []
        remaining_bytes = limits.output_bytes
        for node in graph.order:
            start = monotonic()
            logs.append((node, 0, 0, False, False))
            count = 0
            for port in node.info.outputs:
                address = (node.id, port.name)
                if target == node.id and request and request.port and request.port != port.name:
                    continue
                if schema_only and address not in graph.states:
                    continue
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("画布超时")
                if target and target != node.id:
                    continue
                state = graph.states[address].shape if schema_only and not inference else outputs[address]
                if monotonic() > deadline:
                    raise TimeoutError("画布超时")
                visible = state.visible(schema_only)
                count += visible.height
                logs[-1] = (node, int((monotonic() - start) * 1000), count, state.hidden, True)
                if tracker:
                    tracker.current = next(n for n in tracker.status.nodes if n.node_id == node.id)
                if visible.height > limits.max_rows:
                    raise LimitExceeded("预览超过行数上限，请指定筛选后的节点")
                insight = await asyncio.to_thread(facts.capture, node, port.name, state) if facts else None
                if isinstance(node, ChartNode) and facts:
                    visible = facts.chart_data(node.id, port.name, visible.clear())
                if monotonic() > deadline:
                    raise TimeoutError("画布超时")
                results.append(
                    dto.NodeResult(
                        insight=insight,
                        node_id=node.id,
                        port=port.name,
                        columns={k: str(v) for k, v in visible.schema.items()},
                        rows=visible.to_dicts(),
                        suppressed=state.hidden and not schema_only,
                        small_groups=0 if schema_only else state.small_groups,
                        min_group_size=limits.threshold,
                        dimensions=list(state.view.dimensions),
                        schema_only=schema_only or state.view.person_key is not None,
                        protected_display="—" if state.hidden and not schema_only else None,
                    )
                )
                # Arrow 中的列名只占一次，转成逐行 JSON 后还需核对实际响应体积。
                remaining_bytes -= len(results[-1].model_dump_json().encode())
                if remaining_bytes < 0:
                    raise LimitExceeded("分析响应超过字节上限")
        result = dto.AnalysisResult(nodes=results)
        result._facts = facts
        return result
    except CombinationError as exc:
        raise _invalid([Issue(code=exc.code, node_id=exc.node_id, field=exc.field)]) from exc
    except WorkerCrashed as exc:
        raise AppError(ErrorCode.INTERNAL_ERROR, "分析进程异常退出，请联系管理员") from exc
    except IsolationError as exc:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立分析进程隔离，请联系管理员检查运行环境") from exc
    except LimitExceeded as exc:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析超过资源上限，请缩小范围") from exc
    except TimeoutError as exc:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "分析运行超时，请缩小范围或单独预览节点") from exc
    except (ValueError, TypeError, pl.exceptions.PolarsError, OverflowError) as exc:
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析节点参数、列结构或资源限制不符合要求") from exc


_NODE = TypeAdapter[Node](Node)


async def _candidate(
    ctx: TenantContext,
    db: AsyncSession,
    payload: dto.DraftContent,
    box: SecretBox,
    settings: Settings,
    *,
    inference: runs.RunTracker | None = None,
) -> tuple[AnalysisCanvas | None, Plan | None, dto.DraftValidation]:
    row = await _base(ctx, db, payload)
    issues = []
    nodes: list[Node] = []
    for item in payload.definition.nodes:
        if item.type == "python":
            _require(ctx, ANALYSIS_PYTHON_AUTHOR)
        try:
            nodes.append(_NODE.validate_python(item.model_dump()))
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False):
                loc = error["loc"]
                field = (
                    str(loc[2]) if len(loc) > 2 and loc[1] == "config" and error["type"] != "extra_forbidden" else None
                )
                issues.append(Issue(code="invalid_config", node_id=item.id, field=field))
    await _check_draft_sources(ctx, db, payload.dataset_versions)
    if not any(isinstance(n, DatasetNode) for n in nodes):
        return row, None, dto.DraftValidation(nodes=[], issues=[*issues, Issue(code="source_count")], sql_pending=[])
    # 不完整配置不进入受检计划。保留合法上游的结构，任何问题都阻断整图预览。
    ids = {n.id for n in nodes}
    plan = Plan(
        schema_version=2,
        nodes=nodes,
        edges=[e for e in payload.definition.edges if e.source in ids and e.target in ids]
        if issues
        else payload.definition.edges,
        positions=payload.definition.positions,
    )
    _check_constants(plan, payload.parameters)
    views = await _sources(ctx, db, plan.dataset_ids, box, settings, structure_only=True, executing=False)
    graph = PlanGraph(plan)
    result = await _evaluate(
        graph, payload.parameters, None, views, _limits(ctx), True, [], issues=issues, inference=inference
    )
    if inference:
        # 手工搭图可暂留仅有结构的涉人分支。提案不得把未汇总的涉人端口当作输出。
        connected = {(edge.source, edge.source_port) for edge in plan.edges}
        for address, state in graph.states.items():
            if state.person_related and not state.protected and address not in connected:
                issues.append(Issue(code="person_needs_aggregate", node_id=address[0], port=address[1]))
    validation = dto.DraftValidation(nodes=result.nodes, issues=issues, sql_pending=[])
    validation._ports = graph.states
    return row, plan, validation


async def validate_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.DraftContent,
    box: SecretBox,
    settings: Settings,
) -> dto.DraftValidation:
    ctx = await _snapshot(ctx, db, platform)
    row, plan, result = await _candidate(ctx, db, payload, box, settings)
    if plan and any(isinstance(n, SqlNode) for n in plan.nodes):
        known = await proposals.known_drafts(ctx, db, plan, sql_only=True)
        result.sql_pending = _pending_sql(plan, _stored(row) if row else None, known)
    return result


def _check_python(row: AnalysisCanvas, plan: Plan) -> None:
    for node in plan.nodes:
        if isinstance(node, PythonNode):
            source = dto.PythonProvenance.model_validate(row.python_provenance[node.id])
            raw = row.confirmations.get(node.id)
            stamp = dto.Stamp.model_validate(raw) if raw else None
            if (
                not stamp
                or not source.version <= stamp.version <= row.version
                or source.origin != node.config.code_source
                or source.code_sha256 != digest(node.config.code)
                or stamp.confirmed_code_sha256 != source.code_sha256
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "Python 代码尚未确认")


def _restore_code(row: AnalysisCanvas | None, plan: Plan, parameters: list[Parameter]) -> Plan:
    stored = _stored(row) if row else None
    if stored and row:
        _check_python(row, stored)
    originals = {n.id: n for n in stored.nodes} if stored else {}
    declarations = [Parameter.model_validate(p) for p in row.parameters] if row else []
    nodes: list[Node] = []
    for node in plan.nodes:
        if isinstance(node, PythonNode | SqlNode):
            original = originals.get(node.id)
            if (
                stored is None
                or original is None
                or original != node
                or _lineage(stored, declarations, node.id) != _lineage(plan, parameters, node.id)
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "请先正式保存代码及其上游，确认 Python 后再预览")
            nodes.append(original)
        else:
            nodes.append(node)
    return plan.model_copy(update={"nodes": nodes})


async def preview_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.DraftPreview,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.DraftResult:
    _require(ctx, ANALYSIS_CANVAS_EXECUTE)
    async with runs.RunTracker(ctx, db, payload.run_id, _limits(ctx), payload.canvas_id, candidate=True) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        _require(ctx, ANALYSIS_CANVAS_EXECUTE)
        row, plan, validation = await _candidate(ctx, db, payload, box, settings)
        if validation.issues or plan is None:
            raise _invalid(validation.issues)
        restored = _restore_code(row, plan, payload.parameters)
        request = dto.Run(
            run_id=payload.run_id,
            version=row.version if row else 1,
            node_id=payload.node_id,
            port=payload.port,
            parameters=payload.values,
        )
        result = await _run(
            ctx,
            db,
            restored,
            payload.parameters,
            request,
            box,
            settings,
            payload.canvas_id,
            recipe=bool(payload.parameters),
            schema_only=False,
            candidate=True,
            tracker=tracker,
            clock=clock,
        )
    return dto.DraftResult(nodes=result.nodes, status=tracker.status)


async def run_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    identifier: UUID,
    request: dto.Run,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    *,
    schema_only: bool,
) -> dto.AnalysisResult:
    if not schema_only:
        _require(ctx, ANALYSIS_CANVAS_EXECUTE)
    async with (
        nullcontext()
        if schema_only
        else runs.RunTracker(ctx, db, request.run_id, _limits(ctx), identifier, candidate=False)
    ) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        row = await _canvas(ctx, db, identifier, request.version)
        plan = _stored(row)
        if not schema_only:
            _require(ctx, ANALYSIS_CANVAS_EXECUTE)
            _check_python(row, plan)
        parameters = [Parameter.model_validate(p) for p in row.parameters]
        result = await _run(
            ctx,
            db,
            plan,
            parameters,
            request,
            box,
            settings,
            identifier,
            recipe=row.is_recipe,
            schema_only=schema_only,
            candidate=False,
            tracker=tracker,
            clock=clock,
        )
    if tracker:
        result.status = tracker.status
    return result


# 运行状态及取消只面向发起人，禁止注册为 AI 工具。
async def run_status(ctx: TenantContext, db: AsyncSession, identifier: UUID, *, cancel: bool) -> dto.RunStatus:
    _require(ctx, ANALYSIS_CANVAS_EXECUTE)
    return await runs.status(ctx, db, identifier, cancel=cancel)


async def _run(
    ctx: TenantContext,
    db: AsyncSession,
    plan: Plan,
    parameters: list[Parameter],
    request: dto.Run,
    box: SecretBox,
    settings: Settings,
    identifier: UUID | None,
    *,
    recipe: bool,
    schema_only: bool,
    candidate: bool,
    clock: UtcClock,
    tracker: runs.RunTracker | None,
) -> dto.AnalysisResult:
    graph = PlanGraph(plan, request.node_id)
    if graph.issues:
        raise _invalid(graph.issues)
    if request.port and not any(
        n.id == request.node_id and request.port in {p.name for p in n.info.outputs} for n in graph.order
    ):
        raise _invalid([Issue(code="unknown_output", node_id=request.node_id, port=request.port)])
    dependencies = await _dependencies(ctx, db, plan.dataset_ids)
    if not dependencies:
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    dataset_ids = _audit_ids(plan.dataset_ids)
    views = await _sources(
        ctx, db, graph.input_ids, box, settings, structure_only=schema_only, executing=not schema_only
    )
    other_sources = {k: v for k, v in dependencies.items() if k not in views}
    limits = _limits(ctx)
    binding = None
    execution = None
    if not schema_only:
        versions = await _versions(db, plan.dataset_ids)
        config = get_active_config_store()
        execution = Execution(
            tenant=ctx.tenant_id,
            account=ctx.require_human_account_id(),
            employee=ctx.employee_id,
            policy=ctx.grants.policy_version,
            config=(config.platform_version, config.tenant_version(ctx.tenant_id)),
            dataset_versions=versions,
            other_sources=other_sources,
            views=views,
            values=request.parameters,
            threshold=limits.threshold,
            mode="candidate" if candidate else "preview" if request.node_id else "run",
        )
        # 草稿可能沿用正式画布的编号和版本，不为其预览签发正式画布凭据。
        if not candidate and identifier is not None and _check(ctx, AI_ASSISTANT_USE) and not ctx.is_service_account:
            binding = evidence.binding(ctx, identifier, request.version, versions, limits.threshold)
    await db.rollback()
    if tracker:
        tracker.prepare(graph, recipe)
        result = await _evaluate(
            graph,
            parameters,
            request,
            views,
            limits,
            False,
            [],
            execution=execution,
            tracker=tracker,
            other_sources=other_sources,
        )
        if binding is not None:
            evidence.attach_evidence(result, plan, box, binding, clock)
            if len(result.model_dump_json().encode()) > limits.output_bytes:
                raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析响应超过字节上限，请缩小范围")
        return result
    logs: list[_Log] = []
    start = monotonic()
    success = False
    try:
        result = await _evaluate(graph, parameters, request, views, limits, True, logs, other_sources=other_sources)
        success = True
        return result
    finally:

        async def audit(
            action: TenantAuditAction, ok: bool, elapsed: int, count: int, hidden: bool, n: Node | None = None
        ) -> None:
            await write_tenant_audit(
                db,
                action=action,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=ctx.require_human_account_id("画布仅供员工使用"),
                actor_employee_id=ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED if ok else TenantAuditOutcome.DENIED,
                denied_reason=None if ok else "分析执行失败",
                target_type="analysis_draft" if candidate else "analysis_canvas",
                target_id=identifier,
                detail={
                    "dataset_ids": dataset_ids,
                    "node_id": n.id if n else "",
                    "node_type": "schema",
                    "sha256": digest(n.config.code)
                    if isinstance(n, PythonNode)
                    else digest(n.config.sql)
                    if isinstance(n, SqlNode)
                    else "",
                    "duration_ms": elapsed,
                    "row_count": count,
                    "suppressed": hidden,
                },
            )

        for n, elapsed, count, hidden, ok in logs:
            await audit(TenantAuditAction.ANALYSIS_NODE_EXECUTE, ok, elapsed, count, hidden, n)
        await audit(
            TenantAuditAction.ANALYSIS_RECIPE_EXECUTE if recipe else TenantAuditAction.ANALYSIS_CANVAS_EXECUTE,
            success,
            int((monotonic() - start) * 1000),
            sum(log[2] for log in logs),
            any(log[3] for log in logs),
        )
        await db.commit()
