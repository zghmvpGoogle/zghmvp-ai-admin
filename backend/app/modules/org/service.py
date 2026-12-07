# 不注册 AI 工具的原因：签定表未开放组织写入给 AI，本模块不注册 AI 工具（无 tools.py）。
# R8 白名单范围说明：app.modules.org.service 列入 DEPARTMENT_CLOSURE_ALLOWLIST，仅用于在部门树
#   新增 / 移动 / 删除时维护部门闭包表，并向 users 模块提供子树编号展开与可选部门森林祖先补全，
#   绝不在此做业务数据范围过滤（数据范围过滤统一调用 app.auth 的 scope_filter / scope_filter_all）。
# 租户写事务固定锁序：enter_tenant_write_guard（平台库 SET LOCAL lock_timeout = '5s' + Tenant FOR SHARE ->
#   租户库 SET LOCAL lock_timeout = '5s' + lock_policy_version + 实时复核会话/成员/租户/员工与授权）->
#   Department FOR KEY SHARE ORDER BY id ASC（叶子部门删除在同一策略版本行锁互斥下复核六类引用计数全为 0 后，
#   先删闭包行再执行全模块唯一的 delete(Department)；提交时先提交租户库再释放平台库 Tenant FOR SHARE）。
"""租户组织部门树服务层：完整树读取、新增/编辑/移动闭包重算/删除引用守卫及跨模块辅助查询。"""

import contextlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, NoReturn
from uuid import UUID, uuid4

import sqlalchemy as sa
from psycopg import errors as psycopg_errors
from pydantic import JsonValue
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth import (
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    authorize_record,
    bump_policy_version,
    scope_filter,
    write_tenant_audit,
)
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ORG_DEPARTMENT_CREATE,
    ORG_DEPARTMENT_DELETE,
    ORG_DEPARTMENT_READ,
    ORG_DEPARTMENT_UPDATE,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import EmployeeDenyRule, EmployeeRoleAssignment, RoleScopeDepartment
from app.modules.org.schemas import (
    MAX_DEPARTMENT_TREE_DEPTH,
    SORT_ORDER_MAX,
    CreateDepartmentRequest,
    DepartmentNode,
    DepartmentReferences,
    DepartmentTreeNode,
    DepartmentTreeResponse,
    FilterDepartmentNode,
    MoveDepartmentRequest,
    UpdateDepartmentRequest,
)

_DEPARTMENT_CONFLICT_MESSAGE: Final[str] = "部门已被他人修改，请刷新后重试"
_PARENT_NOT_FOUND_MESSAGE: Final[str] = "上级部门不存在"
_DEPARTMENT_NOT_FOUND_MESSAGE: Final[str] = "部门不存在"
_DUPLICATE_NAME_MESSAGE: Final[str] = "同一上级部门下已存在同名部门"
_DUPLICATE_DINGTALK_MESSAGE: Final[str] = "钉钉部门 ID 已被其他部门使用"


@dataclass(frozen=True, slots=True)
class DepartmentSnapshot:
    """用于纯内存树组装与测试核验的轻量部门行快照。"""

    id: UUID
    parent_id: UUID | None
    name: str
    sort_order: int
    dingtalk_dept_id: str | None
    version: int


def _field_error(loc: Sequence[str | int], code: str, message: str) -> dict[str, JsonValue]:
    return {"loc": list(loc), "code": code, "message": message}


def _validation_error(loc: Sequence[str | int], code: str, message: str) -> AppError:
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [_field_error(loc, code, message)]},
    )


def _raise_validation_error(loc: Sequence[str | int], code: str, message: str) -> NoReturn:
    raise _validation_error(loc, code, message)


def _normalize_department_name(raw_name: str) -> str:
    if "\x00" in raw_name:
        _raise_validation_error(("body", "name"), "invalid_name", "部门名称不能包含非法空字符")
    cleaned = raw_name.strip()
    if not cleaned or len(cleaned) > 64:
        _raise_validation_error(("body", "name"), "invalid_name", "部门名称长度须为 1–64 个字符")
    return cleaned


def _normalize_dingtalk_dept_id(raw_value: str | None) -> str | None:
    if raw_value is None:
        return None
    if "\x00" in raw_value:
        _raise_validation_error(("body", "dingtalk_dept_id"), "invalid_dingtalk_dept_id", "钉钉部门 ID 不能包含空字符")
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > 128:
        _raise_validation_error(
            ("body", "dingtalk_dept_id"),
            "invalid_dingtalk_dept_id",
            "钉钉部门 ID 不能为空白且长度不能超过 128 个字符",
        )
    return cleaned


def _map_department_integrity_error(
    exc: IntegrityError,
    *,
    duplicate_name_loc: Sequence[str | int],
) -> AppError | None:
    orig = exc.orig
    if not isinstance(orig, psycopg_errors.UniqueViolation):
        return None
    constraint_name = orig.diag.constraint_name
    if constraint_name == "uq_departments_parent_id_name":
        return _validation_error(duplicate_name_loc, "duplicate_department_name", _DUPLICATE_NAME_MESSAGE)
    if constraint_name == "uq_departments_dingtalk_dept_id":
        return _validation_error(
            ("body", "dingtalk_dept_id"),
            "duplicate_dingtalk_dept_id",
            _DUPLICATE_DINGTALK_MESSAGE,
        )
    return None


def _to_department_node(dept: Department, *, employee_count: int) -> DepartmentNode:
    return DepartmentNode(
        department_id=dept.id,
        name=dept.name,
        sort_order=dept.sort_order,
        dingtalk_dept_id=dept.dingtalk_dept_id,
        employee_count=employee_count,
        version=dept.version,
    )


def _sort_key(item: DepartmentSnapshot) -> tuple[int, str, UUID]:
    return (item.sort_order, item.name, item.id)


def assemble_department_tree(
    departments: Sequence[DepartmentSnapshot],
    employee_counts: Mapping[UUID, int],
) -> DepartmentTreeNode:
    """将扁平部门快照集合按 (sort_order, name, id) 迭代组装为单根部门树；根缺失或悬挂/成环节点时 Fail-Fast。"""
    roots = [item for item in departments if item.parent_id is None]
    if len(roots) != 1:
        raise RuntimeError(f"租户部门树根部门数量异常（预期 1 个，实际 {len(roots)} 个）")

    by_id = {item.id: item for item in departments}
    if len(by_id) != len(departments):
        raise RuntimeError("部门树快照存在重复部门编号")

    children_by_parent: dict[UUID, list[DepartmentSnapshot]] = {}
    for item in departments:
        if item.parent_id is not None:
            if item.parent_id not in by_id:
                raise RuntimeError(f"部门 {item.id} 的上级部门 {item.parent_id} 不存在")
            children_by_parent.setdefault(item.parent_id, []).append(item)

    for sibling_list in children_by_parent.values():
        sibling_list.sort(key=_sort_key)

    order: list[DepartmentSnapshot] = [roots[0]]
    visited: set[UUID] = {roots[0].id}
    idx = 0
    while idx < len(order):
        curr = order[idx]
        idx += 1
        for child in children_by_parent.get(curr.id, ()):
            if child.id in visited:
                raise RuntimeError(f"部门树检测到非法环引用：{child.id}")
            visited.add(child.id)
            order.append(child)

    if len(visited) != len(departments):
        raise RuntimeError("部门树存在未挂载到根部门的孤立或成环节点")

    built_by_id: dict[UUID, DepartmentTreeNode] = {}
    for node in reversed(order):
        built_by_id[node.id] = DepartmentTreeNode(
            department_id=node.id,
            name=node.name,
            sort_order=node.sort_order,
            dingtalk_dept_id=node.dingtalk_dept_id,
            employee_count=employee_counts.get(node.id, 0),
            version=node.version,
            children=[built_by_id[child.id] for child in children_by_parent.get(node.id, ())],
        )
    return built_by_id[roots[0].id]


def assemble_selectable_department_forest(
    departments: Sequence[DepartmentSnapshot],
    selectable_ids: Collection[UUID],
) -> list[FilterDepartmentNode]:
    """将已包含祖先路径的部门快照迭代组装为可选部门森林，非可选祖先节点标记 selectable=False。"""
    if not departments:
        return []

    selectable_set = frozenset(selectable_ids)
    by_id = {item.id: item for item in departments}
    if len(by_id) != len(departments):
        raise RuntimeError("可选部门森林存在重复部门编号")

    top_nodes: list[DepartmentSnapshot] = []
    children_by_parent: dict[UUID, list[DepartmentSnapshot]] = {}

    for item in departments:
        if item.parent_id is None or item.parent_id not in by_id:
            top_nodes.append(item)
        else:
            children_by_parent.setdefault(item.parent_id, []).append(item)

    top_nodes.sort(key=_sort_key)
    for sibling_list in children_by_parent.values():
        sibling_list.sort(key=_sort_key)

    order: list[DepartmentSnapshot] = []
    visited: set[UUID] = set()
    for root in top_nodes:
        if root.id in visited:
            raise RuntimeError(f"可选部门森林检测到非法环引用：{root.id}")
        visited.add(root.id)
        order.append(root)

    idx = 0
    while idx < len(order):
        curr = order[idx]
        idx += 1
        for child in children_by_parent.get(curr.id, ()):
            if child.id in visited:
                raise RuntimeError(f"可选部门森林检测到非法环引用：{child.id}")
            visited.add(child.id)
            order.append(child)

    if len(visited) != len(departments):
        raise RuntimeError("可选部门森林检测到非法环引用")

    built_by_id: dict[UUID, FilterDepartmentNode] = {}
    for node in reversed(order):
        built_by_id[node.id] = FilterDepartmentNode(
            department_id=node.id,
            name=node.name,
            selectable=node.id in selectable_set,
            children=[built_by_id[child.id] for child in children_by_parent.get(node.id, ())],
        )
    return [built_by_id[root.id] for root in top_nodes]


def _snapshot_from_orm(dept: Department) -> DepartmentSnapshot:
    return DepartmentSnapshot(
        id=dept.id,
        parent_id=dept.parent_id,
        name=dept.name,
        sort_order=dept.sort_order,
        dingtalk_dept_id=dept.dingtalk_dept_id,
        version=dept.version,
    )


async def _count_primary_member_employees(tenant_session: AsyncSession, department_id: UUID) -> int:
    count = (
        await tenant_session.execute(
            select(func.count(Employee.id)).where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.primary_department_id == department_id,
            )
        )
    ).scalar_one()
    return int(count)


# 不注册为 AI 工具：签定表未开放组织读取/写入为 AI 工具（v1 仅开放受限员工列表筛选与记录摘要）。
async def get_department_tree(tenant_session: AsyncSession) -> DepartmentTreeResponse:
    """读取当前租户完整部门树及各部门主部门正式成员人数（组织结构不按数据范围裁剪）。"""
    dept_rows = (await tenant_session.execute(select(Department))).scalars().all()
    count_rows = (
        await tenant_session.execute(
            select(Employee.primary_department_id, func.count(Employee.id))
            .where(
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.primary_department_id.is_not(None),
            )
            .group_by(Employee.primary_department_id)
        )
    ).all()
    employee_counts = {dept_id: int(cnt) for dept_id, cnt in count_rows if dept_id is not None}
    snapshots = [_snapshot_from_orm(row) for row in dept_rows]
    return DepartmentTreeResponse(root=assemble_department_tree(snapshots, employee_counts))


# 不注册为 AI 工具：签定表未开放组织写入给 AI。
async def create_department(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateDepartmentRequest,
    clock: UtcClock = utc_now,
) -> DepartmentNode:
    """在上级部门下新增子部门、维护部门闭包、递增策略版本并记录租户操作审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ORG_DEPARTMENT_CREATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        parent = (
            await tenant_session.execute(
                select(Department)
                .where(Department.id == payload.parent_id)
                .order_by(Department.id.asc())
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if parent is None:
            raise AppError(ErrorCode.NOT_FOUND, _PARENT_NOT_FOUND_MESSAGE)

        if not authorize_record(
            fresh_ctx,
            ORG_DEPARTMENT_CREATE,
            domain_id=parent.id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该上级部门下新增子部门")

        clean_name = _normalize_department_name(payload.name)
        clean_dingtalk = _normalize_dingtalk_dept_id(payload.dingtalk_dept_id)

        parent_depth = int(
            (
                await tenant_session.execute(
                    select(func.coalesce(func.max(DepartmentClosure.depth), 0)).where(
                        DepartmentClosure.descendant_id == parent.id
                    )
                )
            ).scalar_one()
        )
        if parent_depth + 1 > MAX_DEPARTMENT_TREE_DEPTH:
            _raise_validation_error(
                ("body", "parent_id"),
                "max_depth_exceeded",
                "部门层级深度不能超过上限",
            )

        dup_sibling = (
            await tenant_session.execute(
                select(Department.id).where(
                    Department.parent_id == parent.id,
                    Department.name == clean_name,
                )
            )
        ).scalar_one_or_none()
        if dup_sibling is not None:
            _raise_validation_error(("body", "name"), "duplicate_department_name", _DUPLICATE_NAME_MESSAGE)

        if clean_dingtalk is not None:
            dup_dingtalk = (
                await tenant_session.execute(select(Department.id).where(Department.dingtalk_dept_id == clean_dingtalk))
            ).scalar_one_or_none()
            if dup_dingtalk is not None:
                _raise_validation_error(
                    ("body", "dingtalk_dept_id"),
                    "duplicate_dingtalk_dept_id",
                    _DUPLICATE_DINGTALK_MESSAGE,
                )

        if payload.sort_order is not None:
            resolved_sort_order = payload.sort_order
        else:
            max_sort = int(
                (
                    await tenant_session.execute(
                        select(func.coalesce(func.max(Department.sort_order), -1)).where(
                            Department.parent_id == parent.id
                        )
                    )
                ).scalar_one()
            )
            if max_sort >= SORT_ORDER_MAX:
                _raise_validation_error(
                    ("body", "sort_order"),
                    "sort_order_overflow",
                    "同级部门排序号已达上限，请调整同级排序后重试",
                )
            resolved_sort_order = max_sort + 1

        new_dept = Department(
            id=uuid4(),
            parent_id=parent.id,
            name=clean_name,
            sort_order=resolved_sort_order,
            dingtalk_dept_id=clean_dingtalk,
            version=1,
        )
        tenant_session.add(new_dept)
        await tenant_session.flush()

        ancestor_links = select(
            DepartmentClosure.ancestor_id,
            sa.literal(new_dept.id, type_=sa.Uuid(as_uuid=True)),
            DepartmentClosure.depth + 1,
        ).where(DepartmentClosure.descendant_id == parent.id)
        self_link = select(
            sa.literal(new_dept.id, type_=sa.Uuid(as_uuid=True)),
            sa.literal(new_dept.id, type_=sa.Uuid(as_uuid=True)),
            sa.literal(0, type_=sa.Integer),
        )
        await tenant_session.execute(
            sa.insert(DepartmentClosure).from_select(
                ["ancestor_id", "descendant_id", "depth"],
                sa.union_all(ancestor_links, self_link),
            )
        )

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DEPARTMENT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="department",
            target_id=new_dept.id,
            detail={
                "name": clean_name,
                "parent_id": str(parent.id),
                "parent_name": parent.name,
                "sort_order": resolved_sort_order,
                "has_dingtalk_dept_id": clean_dingtalk is not None,
            },
        )
        node = _to_department_node(new_dept, employee_count=0)
        await tenant_session.commit()
        await platform_session.rollback()
        return node
    except BaseException as exc:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        if isinstance(exc, IntegrityError):
            mapped = _map_department_integrity_error(exc, duplicate_name_loc=("body", "name"))
            if mapped is not None:
                raise mapped from exc
        raise


# 不注册为 AI 工具：签定表未开放组织写入给 AI。
async def update_department(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    department_id: UUID,
    payload: UpdateDepartmentRequest,
    clock: UtcClock = utc_now,
) -> DepartmentNode:
    """编辑部门名称、同级排序与钉钉部门 ID（不改变树结构故不递增策略版本；无变更时不升版本、不记审计）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ORG_DEPARTMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        dept = (
            await tenant_session.execute(
                select(Department)
                .where(Department.id == department_id)
                .order_by(Department.id.asc())
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if dept is None:
            raise AppError(ErrorCode.NOT_FOUND, _DEPARTMENT_NOT_FOUND_MESSAGE)

        if not authorize_record(
            fresh_ctx,
            ORG_DEPARTMENT_UPDATE,
            domain_id=dept.id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑该部门")

        if dept.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _DEPARTMENT_CONFLICT_MESSAGE,
                detail={"current_version": dept.version},
            )

        clean_name = _normalize_department_name(payload.name)
        clean_dingtalk = _normalize_dingtalk_dept_id(payload.dingtalk_dept_id)

        if dept.parent_id is not None and clean_name != dept.name:
            dup_sibling = (
                await tenant_session.execute(
                    select(Department.id).where(
                        Department.parent_id == dept.parent_id,
                        Department.name == clean_name,
                        Department.id != dept.id,
                    )
                )
            ).scalar_one_or_none()
            if dup_sibling is not None:
                _raise_validation_error(("body", "name"), "duplicate_department_name", _DUPLICATE_NAME_MESSAGE)

        if clean_dingtalk is not None and clean_dingtalk != dept.dingtalk_dept_id:
            dup_dingtalk = (
                await tenant_session.execute(
                    select(Department.id).where(
                        Department.dingtalk_dept_id == clean_dingtalk,
                        Department.id != dept.id,
                    )
                )
            ).scalar_one_or_none()
            if dup_dingtalk is not None:
                _raise_validation_error(
                    ("body", "dingtalk_dept_id"),
                    "duplicate_dingtalk_dept_id",
                    _DUPLICATE_DINGTALK_MESSAGE,
                )

        employee_count = await _count_primary_member_employees(tenant_session, dept.id)
        name_from = dept.name
        sort_order_from = dept.sort_order
        dingtalk_from = dept.dingtalk_dept_id

        if clean_name == name_from and payload.sort_order == sort_order_from and clean_dingtalk == dingtalk_from:
            node = _to_department_node(dept, employee_count=employee_count)
            await tenant_session.rollback()
            await platform_session.rollback()
            return node

        dept.name = clean_name
        dept.sort_order = payload.sort_order
        dept.dingtalk_dept_id = clean_dingtalk
        dept.version = dept.version + 1
        dept.updated_at = read_clock(clock)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DEPARTMENT_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="department",
            target_id=dept.id,
            detail={
                "name_from": name_from,
                "name_to": clean_name,
                "sort_order_from": sort_order_from,
                "sort_order_to": payload.sort_order,
                "dingtalk_dept_id_changed": dingtalk_from != clean_dingtalk,
            },
        )
        node = _to_department_node(dept, employee_count=employee_count)
        await tenant_session.commit()
        await platform_session.rollback()
        return node
    except BaseException as exc:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        if isinstance(exc, IntegrityError):
            mapped = _map_department_integrity_error(exc, duplicate_name_loc=("body", "name"))
            if mapped is not None:
                raise mapped from exc
        raise


# 不注册为 AI 工具：签定表未开放组织写入给 AI。
async def move_department(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    department_id: UUID,
    payload: MoveDepartmentRequest,
    clock: UtcClock = utc_now,
) -> DepartmentNode:
    """将非根部门移动到新上级部门下、重算子树祖先闭包、递增策略版本并记录审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ORG_DEPARTMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        locked_rows = (
            (
                await tenant_session.execute(
                    select(Department)
                    .where(Department.id.in_({department_id, payload.new_parent_id}))
                    .order_by(Department.id.asc())
                    .with_for_update(key_share=True)
                )
            )
            .scalars()
            .all()
        )
        locked_by_id = {row.id: row for row in locked_rows}

        dept = locked_by_id.get(department_id)
        if dept is None:
            raise AppError(ErrorCode.NOT_FOUND, _DEPARTMENT_NOT_FOUND_MESSAGE)

        if dept.parent_id is None:
            _raise_validation_error(
                ("path", "department_id"),
                "root_department_immutable",
                "根部门不能移动",
            )

        new_parent = locked_by_id.get(payload.new_parent_id)
        if new_parent is None:
            raise AppError(ErrorCode.NOT_FOUND, _PARENT_NOT_FOUND_MESSAGE)

        if not (
            authorize_record(
                fresh_ctx,
                ORG_DEPARTMENT_UPDATE,
                domain_id=dept.id,
                owner_employee_id=None,
            )
            and authorize_record(
                fresh_ctx,
                ORG_DEPARTMENT_UPDATE,
                domain_id=new_parent.id,
                owner_employee_id=None,
            )
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权移动该部门或无目标上级部门权限")

        if dept.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _DEPARTMENT_CONFLICT_MESSAGE,
                detail={"current_version": dept.version},
            )

        in_subtree = (
            await tenant_session.execute(
                select(sa.literal(1)).where(
                    DepartmentClosure.ancestor_id == dept.id,
                    DepartmentClosure.descendant_id == new_parent.id,
                )
            )
        ).scalar_one_or_none()
        if in_subtree is not None:
            _raise_validation_error(
                ("body", "new_parent_id"),
                "invalid_parent",
                "不能将部门移动到其自身或下级部门下",
            )

        employee_count = await _count_primary_member_employees(tenant_session, dept.id)
        old_parent_id = dept.parent_id
        if new_parent.id == old_parent_id:
            node = _to_department_node(dept, employee_count=employee_count)
            await tenant_session.rollback()
            await platform_session.rollback()
            return node

        new_parent_depth = int(
            (
                await tenant_session.execute(
                    select(func.coalesce(func.max(DepartmentClosure.depth), 0)).where(
                        DepartmentClosure.descendant_id == new_parent.id
                    )
                )
            ).scalar_one()
        )
        subtree_max_rel_depth = int(
            (
                await tenant_session.execute(
                    select(func.coalesce(func.max(DepartmentClosure.depth), 0)).where(
                        DepartmentClosure.ancestor_id == dept.id
                    )
                )
            ).scalar_one()
        )
        if new_parent_depth + 1 + subtree_max_rel_depth > MAX_DEPARTMENT_TREE_DEPTH:
            _raise_validation_error(
                ("body", "new_parent_id"),
                "max_depth_exceeded",
                "部门层级深度不能超过上限",
            )

        dup_at_target = (
            await tenant_session.execute(
                select(Department.id).where(
                    Department.parent_id == new_parent.id,
                    Department.name == dept.name,
                    Department.id != dept.id,
                )
            )
        ).scalar_one_or_none()
        if dup_at_target is not None:
            _raise_validation_error(
                ("body", "new_parent_id"),
                "duplicate_department_name",
                _DUPLICATE_NAME_MESSAGE,
            )

        old_parent_name = (
            await tenant_session.execute(select(Department.name).where(Department.id == old_parent_id))
        ).scalar_one_or_none()
        if old_parent_name is None:
            raise RuntimeError(f"部门 {dept.id} 的原上级部门 {old_parent_id} 不存在")

        subtree_size = int(
            (
                await tenant_session.execute(
                    select(func.count()).select_from(DepartmentClosure).where(DepartmentClosure.ancestor_id == dept.id)
                )
            ).scalar_one()
        )

        dept.parent_id = new_parent.id
        dept.version = dept.version + 1
        dept.updated_at = read_clock(clock)
        await tenant_session.flush()

        subtree_ids_subq = select(DepartmentClosure.descendant_id).where(DepartmentClosure.ancestor_id == dept.id)
        await tenant_session.execute(
            delete(DepartmentClosure).where(
                DepartmentClosure.descendant_id.in_(subtree_ids_subq),
                DepartmentClosure.ancestor_id.not_in(subtree_ids_subq),
            )
        )

        anc_alias = aliased(DepartmentClosure, name="a")
        sub_alias = aliased(DepartmentClosure, name="s")
        new_links_select = (
            select(
                anc_alias.ancestor_id,
                sub_alias.descendant_id,
                anc_alias.depth + sub_alias.depth + 1,
            )
            .select_from(sa.join(anc_alias, sub_alias, sa.true()))
            .where(
                anc_alias.descendant_id == new_parent.id,
                sub_alias.ancestor_id == dept.id,
            )
        )
        await tenant_session.execute(
            sa.insert(DepartmentClosure).from_select(
                ["ancestor_id", "descendant_id", "depth"],
                new_links_select,
            )
        )

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DEPARTMENT_MOVED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="department",
            target_id=dept.id,
            detail={
                "name": dept.name,
                "parent_id_from": str(old_parent_id),
                "parent_id_to": str(new_parent.id),
                "parent_name_from": old_parent_name,
                "parent_name_to": new_parent.name,
                "subtree_size": subtree_size,
            },
        )
        node = _to_department_node(dept, employee_count=employee_count)
        await tenant_session.commit()
        await platform_session.rollback()
        return node
    except BaseException as exc:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        if isinstance(exc, IntegrityError):
            mapped = _map_department_integrity_error(exc, duplicate_name_loc=("body", "new_parent_id"))
            if mapped is not None:
                raise mapped from exc
        raise


# 不注册为 AI 工具：签定表未开放组织写入给 AI。
async def count_department_references(
    tenant_session: AsyncSession,
    department_id: UUID,
) -> DepartmentReferences:
    """统计指定部门被下级部门、主/兼职员工、角色分配、拒绝规则与角色指定范围引用的数量。"""
    row = (
        await tenant_session.execute(
            select(
                select(func.count(Department.id)).where(Department.parent_id == department_id).scalar_subquery(),
                select(func.count(Employee.id))
                .where(Employee.primary_department_id == department_id)
                .scalar_subquery(),
                select(func.count(EmployeeDepartment.employee_id))
                .where(EmployeeDepartment.department_id == department_id)
                .scalar_subquery(),
                select(func.count(EmployeeRoleAssignment.id))
                .where(EmployeeRoleAssignment.department_id == department_id)
                .scalar_subquery(),
                select(func.count(EmployeeDenyRule.id))
                .where(EmployeeDenyRule.department_id == department_id)
                .scalar_subquery(),
                select(func.count(RoleScopeDepartment.role_id))
                .where(RoleScopeDepartment.department_id == department_id)
                .scalar_subquery(),
            )
        )
    ).one()
    return DepartmentReferences(
        child_departments=int(row[0]),
        primary_employees=int(row[1]),
        part_time_employees=int(row[2]),
        role_assignments=int(row[3]),
        deny_rules=int(row[4]),
        role_scope_departments=int(row[5]),
    )


# 不注册为 AI 工具：签定表未开放组织写入给 AI。
async def delete_department(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    department_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """在策略版本锁互斥下核验六类引用计数为 0 后，删除叶子部门及其闭包行、递增策略版本并记录审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ORG_DEPARTMENT_DELETE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        dept = (
            await tenant_session.execute(
                select(Department)
                .where(Department.id == department_id)
                .order_by(Department.id.asc())
                .with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if dept is None:
            raise AppError(ErrorCode.NOT_FOUND, _DEPARTMENT_NOT_FOUND_MESSAGE)

        if dept.parent_id is None:
            _raise_validation_error(
                ("path", "department_id"),
                "root_department_immutable",
                "根部门不能删除",
            )

        if not authorize_record(
            fresh_ctx,
            ORG_DEPARTMENT_DELETE,
            domain_id=dept.id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权删除该部门")

        references = await count_department_references(tenant_session, dept.id)
        if references.total > 0:
            raise AppError(
                ErrorCode.OBJECT_IN_USE,
                "部门仍被引用，不能删除",
                detail={"references": references.model_dump(mode="json")},
            )

        parent_id = dept.parent_id
        dept_name = dept.name
        parent_name = (
            await tenant_session.execute(select(Department.name).where(Department.id == parent_id))
        ).scalar_one_or_none()
        if parent_name is None:
            raise RuntimeError(f"部门 {dept.id} 的上级部门 {parent_id} 不存在")

        await tenant_session.execute(delete(DepartmentClosure).where(DepartmentClosure.descendant_id == dept.id))
        await tenant_session.execute(delete(Department).where(Department.id == dept.id))

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DEPARTMENT_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="department",
            target_id=dept.id,
            detail={
                "name": dept_name,
                "parent_id": str(parent_id),
                "parent_name": parent_name,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


# 不注册为 AI 工具：供 users 模块内部筛选条件展开与校验复用的跨模块服务函数。
async def subtree_department_ids(
    tenant_session: AsyncSession,
    department_id: UUID,
    *,
    include_descendants: bool = True,
) -> frozenset[UUID]:
    """返回指定部门编号集合（含或不含下级）；未知部门返回空集合，绝不替代 app.auth 数据范围过滤。"""
    stmt = select(DepartmentClosure.descendant_id).where(DepartmentClosure.ancestor_id == department_id)
    if not include_descendants:
        stmt = stmt.where(DepartmentClosure.depth == 0)
    rows = (await tenant_session.execute(stmt)).scalars().all()
    return frozenset(rows)


# 不注册为 AI 工具：供 users 模块 listEmployeeFilterOptions 构建可选部门下拉树的跨模块服务函数。
async def build_selectable_department_forest(
    tenant_session: AsyncSession,
    selectable_ids: Collection[UUID],
) -> list[FilterDepartmentNode]:
    """根据可读部门域集合补齐祖先链路并构建有序可选部门森林（非可选祖先 selectable=False）。"""
    selectable_set = frozenset(selectable_ids)
    if not selectable_set:
        return []

    included_ids = frozenset(
        (
            await tenant_session.execute(
                select(DepartmentClosure.ancestor_id)
                .where(DepartmentClosure.descendant_id.in_(selectable_set))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not included_ids:
        return []

    dept_rows = (
        (await tenant_session.execute(select(Department).where(Department.id.in_(included_ids)))).scalars().all()
    )
    snapshots = [_snapshot_from_orm(row) for row in dept_rows]
    return assemble_selectable_department_forest(snapshots, selectable_set)


# 不注册为 AI 工具：供 users 模块批量补齐部门名称的跨模块服务函数。
async def get_department_names(
    tenant_session: AsyncSession,
    department_ids: Collection[UUID],
) -> dict[UUID, str]:
    """批量查询指定部门编号集合对应的名称映射（不存在的编号不出现在返回字典中）。"""
    target_ids = frozenset(department_ids)
    if not target_ids:
        return {}
    rows = (
        await tenant_session.execute(select(Department.id, Department.name).where(Department.id.in_(target_ids)))
    ).all()
    return {row[0]: row[1] for row in rows}


# 不注册为 AI 工具：供跨模块校验单个部门编号是否存在的服务函数。
async def department_exists(
    tenant_session: AsyncSession,
    department_id: UUID,
) -> bool:
    """检查指定部门在当前租户库中是否存在。"""
    found = (
        await tenant_session.execute(select(Department.id).where(Department.id == department_id))
    ).scalar_one_or_none()
    return found is not None


# 不注册为 AI 工具：供公告等跨模块按当前主体可见部门范围与关键词检索部门目标可选项（仅返回编号与名称）。
async def list_department_target_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    keyword: str | None = None,
    limit: int = 50,
) -> list[tuple[UUID, str]]:
    stmt = select(Department.id, Department.name).where(
        scope_filter(
            ctx,
            ORG_DEPARTMENT_READ,
            domain_column=Department.id,
            owner_column=sa.literal(None, type_=sa.Uuid()),
        )
    )
    if keyword is not None and keyword.strip():
        escaped = keyword.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(Department.name.ilike(f"%{escaped}%", escape="\\"))
    rows = (
        await tenant_session.execute(
            stmt.order_by(Department.sort_order.asc(), Department.name.asc(), Department.id.asc()).limit(limit)
        )
    ).all()
    return [(row[0], row[1]) for row in rows]


__all__ = [
    "DepartmentSnapshot",
    "assemble_department_tree",
    "assemble_selectable_department_forest",
    "build_selectable_department_forest",
    "count_department_references",
    "create_department",
    "delete_department",
    "department_exists",
    "get_department_names",
    "get_department_tree",
    "list_department_target_options",
    "move_department",
    "subtree_department_ids",
    "update_department",
]
