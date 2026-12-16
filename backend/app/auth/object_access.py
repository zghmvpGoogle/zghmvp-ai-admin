"""业务对象级授权统一判定入口（方案“权限系统 → 业务对象权限”，v1 首个对象类型 announcement）。

底座模块：仅依赖 app.auth 与 app.db.tenant，严禁导入任何业务模块。
不注册为 AI 工具：对象级授权判定与协作者写入仅供业务服务层调用。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.db.tenant.departments import DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment
from app.db.tenant.object_grants import (
    ObjectGrant,
    ObjectGrantAccessLevel,
    ObjectGrantGranteeType,
    ObjectGrantObjectType,
)


@dataclass(frozen=True, slots=True)
class ObjectAccessResult:
    """单个业务对象的读/编辑访问判定结果。"""

    can_read: bool
    can_edit: bool
    is_owner: bool
    via_manage_permission: bool


@dataclass(frozen=True, slots=True)
class ObjectGrantSpec:
    """写入 object_grants 时的规范化协作者条目。"""

    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    include_descendants: bool
    access_level: ObjectGrantAccessLevel


async def load_employee_department_sets(
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
) -> tuple[set[UUID], set[UUID]]:
    """返回 (员工直接所属部门集合, 含所有祖先的部门集合)，用于判定部门含下级协作者授权。"""
    primary_dept = (
        await tenant_session.execute(select(Employee.primary_department_id).where(Employee.id == employee_id))
    ).scalar_one_or_none()
    part_time_depts = (
        (
            await tenant_session.execute(
                select(EmployeeDepartment.department_id).where(EmployeeDepartment.employee_id == employee_id)
            )
        )
        .scalars()
        .all()
    )
    direct_depts: set[UUID] = set(part_time_depts)
    if primary_dept is not None:
        direct_depts.add(primary_dept)
    if not direct_depts:
        return set(), set()

    ancestors = (
        (
            await tenant_session.execute(
                select(DepartmentClosure.ancestor_id)
                .where(DepartmentClosure.descendant_id.in_(direct_depts))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return direct_depts, set(ancestors)


def _build_grant_match_clauses(
    *,
    employee_id: UUID,
    direct_depts: set[UUID],
    ancestor_depts: set[UUID],
) -> list[ColumnElement[bool]]:
    match_clauses: list[ColumnElement[bool]] = [
        (ObjectGrant.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value) & (ObjectGrant.grantee_id == employee_id)
    ]
    if direct_depts:
        match_clauses.append(
            (ObjectGrant.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value)
            & (ObjectGrant.include_descendants.is_(False))
            & (ObjectGrant.grantee_id.in_(direct_depts))
        )
    if ancestor_depts:
        match_clauses.append(
            (ObjectGrant.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value)
            & (ObjectGrant.include_descendants.is_(True))
            & (ObjectGrant.grantee_id.in_(ancestor_depts))
        )
    return match_clauses


async def check_objects_access(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    object_type: ObjectGrantObjectType,
    objects: Sequence[tuple[UUID, UUID]],
    manage_permission: str | None = None,
    department_sets: tuple[set[UUID], set[UUID]] | None = None,
) -> dict[UUID, ObjectAccessResult]:
    """批量判定当前租户主体对多个业务对象的读/编辑访问权限，与单对象判定完全等价。"""
    if not objects:
        return {}
    unique_objects: dict[UUID, UUID] = dict(objects)
    denied = ObjectAccessResult(can_read=False, can_edit=False, is_owner=False, via_manage_permission=False)
    if ctx.is_support_session:
        return dict.fromkeys(unique_objects, denied)

    via_manage = bool(manage_permission and ctx.grants.has_permission_anywhere(manage_permission))
    results: dict[UUID, ObjectAccessResult] = {}
    need_grant_ids: list[UUID] = []
    for object_id, owner_employee_id in unique_objects.items():
        is_owner = ctx.employee_id == owner_employee_id
        if is_owner or via_manage:
            results[object_id] = ObjectAccessResult(
                can_read=True,
                can_edit=True,
                is_owner=is_owner,
                via_manage_permission=via_manage,
            )
        else:
            need_grant_ids.append(object_id)

    if not need_grant_ids:
        return results

    direct_depts, ancestor_depts = (
        department_sets
        if department_sets is not None
        else await load_employee_department_sets(tenant_session, employee_id=ctx.employee_id)
    )
    match_clauses = _build_grant_match_clauses(
        employee_id=ctx.employee_id,
        direct_depts=direct_depts,
        ancestor_depts=ancestor_depts,
    )
    rows = (
        await tenant_session.execute(
            select(ObjectGrant.object_id, ObjectGrant.access_level).where(
                ObjectGrant.object_type == object_type,
                ObjectGrant.object_id.in_(need_grant_ids),
                or_(*match_clauses),
            )
        )
    ).all()
    levels_by_id: dict[UUID, set[str]] = {}
    for oid, level in rows:
        levels_by_id.setdefault(oid, set()).add(level)

    for oid in need_grant_ids:
        levels = levels_by_id.get(oid)
        if not levels:
            results[oid] = denied
        else:
            results[oid] = ObjectAccessResult(
                can_read=True,
                can_edit=ObjectGrantAccessLevel.EDIT.value in levels,
                is_owner=False,
                via_manage_permission=False,
            )
    return results


async def check_object_access(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    object_type: ObjectGrantObjectType,
    object_id: UUID,
    owner_employee_id: UUID,
    manage_permission: str | None = None,
) -> ObjectAccessResult:
    """判定当前租户主体对单个业务对象是否具备读/编辑权（所有者 / 全量管理码 / 员工或部门含下级协作者）。"""
    result = await check_objects_access(
        tenant_session,
        ctx=ctx,
        object_type=object_type,
        objects=((object_id, owner_employee_id),),
        manage_permission=manage_permission,
    )
    return result[object_id]


async def list_granted_object_ids(
    tenant_session: AsyncSession,
    *,
    ctx: TenantContext,
    object_type: ObjectGrantObjectType,
    manage_permission: str | None = None,
) -> set[UUID] | None:
    """查询当前主体经 object_grants 可见的对象编号集合；若持有 manage_permission 返回 None（全量可见）。"""
    if ctx.is_support_session:
        return set()
    if manage_permission and ctx.grants.has_permission_anywhere(manage_permission):
        return None

    direct_depts, ancestor_depts = await load_employee_department_sets(
        tenant_session,
        employee_id=ctx.employee_id,
    )
    match_clauses = _build_grant_match_clauses(
        employee_id=ctx.employee_id,
        direct_depts=direct_depts,
        ancestor_depts=ancestor_depts,
    )

    rows = (
        (
            await tenant_session.execute(
                select(ObjectGrant.object_id)
                .where(
                    ObjectGrant.object_type == object_type,
                    or_(*match_clauses),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


async def list_objects_grants(
    tenant_session: AsyncSession,
    *,
    object_type: ObjectGrantObjectType,
    object_ids: Sequence[UUID],
) -> dict[UUID, list[ObjectGrant]]:
    """批量列出多个业务对象的协作者授权条目，每个对象内保持 (granted_at, id) 升序。"""
    unique_ids = list(dict.fromkeys(object_ids))
    if not unique_ids:
        return {}
    rows = (
        (
            await tenant_session.execute(
                select(ObjectGrant)
                .where(ObjectGrant.object_type == object_type, ObjectGrant.object_id.in_(unique_ids))
                .order_by(ObjectGrant.object_id.asc(), ObjectGrant.granted_at.asc(), ObjectGrant.id.asc())
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[UUID, list[ObjectGrant]] = {oid: [] for oid in unique_ids}
    for row in rows:
        grouped[row.object_id].append(row)
    return grouped


async def list_object_grants(
    tenant_session: AsyncSession,
    *,
    object_type: ObjectGrantObjectType,
    object_id: UUID,
) -> list[ObjectGrant]:
    """列出指定业务对象的全部协作者授权条目。"""
    return list(
        (
            await tenant_session.execute(
                select(ObjectGrant)
                .where(ObjectGrant.object_type == object_type, ObjectGrant.object_id == object_id)
                .order_by(ObjectGrant.granted_at.asc(), ObjectGrant.id.asc())
            )
        )
        .scalars()
        .all()
    )


async def replace_object_grants(
    tenant_session: AsyncSession,
    *,
    object_type: ObjectGrantObjectType,
    object_id: UUID,
    grants: Sequence[ObjectGrantSpec],
    granted_by_employee_id: UUID,
    now: datetime,
) -> list[ObjectGrant]:
    """在当前事务内整体替换指定业务对象的协作者授权集合（去重，保留最后声明）。"""
    await tenant_session.execute(
        delete(ObjectGrant).where(
            ObjectGrant.object_type == object_type,
            ObjectGrant.object_id == object_id,
        )
    )
    await tenant_session.flush()

    deduped: dict[tuple[ObjectGrantGranteeType, UUID], ObjectGrantSpec] = {}
    for spec in grants:
        deduped[(spec.grantee_type, spec.grantee_id)] = spec

    created: list[ObjectGrant] = []
    for spec in deduped.values():
        row = ObjectGrant(
            object_type=object_type,
            object_id=object_id,
            grantee_type=spec.grantee_type.value,
            grantee_id=spec.grantee_id,
            include_descendants=(
                spec.include_descendants if spec.grantee_type is ObjectGrantGranteeType.DEPARTMENT else False
            ),
            access_level=spec.access_level.value,
            granted_by_employee_id=granted_by_employee_id,
            granted_at=now,
        )
        tenant_session.add(row)
        created.append(row)
    await tenant_session.flush()
    return created


async def delete_object_grants(
    tenant_session: AsyncSession,
    *,
    object_type: ObjectGrantObjectType,
    object_id: UUID,
) -> int:
    """删除指定业务对象的全部协作者授权条目。"""
    res = await tenant_session.execute(
        delete(ObjectGrant).where(
            ObjectGrant.object_type == object_type,
            ObjectGrant.object_id == object_id,
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


__all__ = [
    "ObjectAccessResult",
    "ObjectGrantAccessLevel",
    "ObjectGrantGranteeType",
    "ObjectGrantObjectType",
    "ObjectGrantSpec",
    "check_object_access",
    "check_objects_access",
    "delete_object_grants",
    "list_granted_object_ids",
    "list_object_grants",
    "list_objects_grants",
    "load_employee_department_sets",
    "replace_object_grants",
]
