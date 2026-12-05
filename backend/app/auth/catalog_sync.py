"""租户权限目录同步与内置角色 tenant_admin 初始化原语（幂等可重入）。

不注册为 AI 工具：权限目录同步与初始租户管理员授权仅供开通任务与逐库迁移器内部调用，严禁开放给 AI 智能体。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.field_policy import FIELD_CATALOG, FieldPolicyLevel
from app.auth.permissions import (
    PermissionDescriptor,
    PermissionScope,
    find_permission_descriptor,
    list_permission_codes,
)
from app.auth.policy_version import (
    PolicyChangePublisher,
    bump_policy_version,
    lock_policy_version,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    Role,
    RoleFieldPolicy,
    RolePermission,
    TenantDataScopeType,
)

TENANT_ADMIN_ROLE_CODE: Final[str] = "tenant_admin"
TENANT_ADMIN_ROLE_NAME: Final[str] = "租户管理员"


@dataclass(frozen=True, slots=True)
class PermissionCatalogSyncResult:
    """单次租户权限目录与内置角色同步的结构化变更结果。"""

    added: tuple[str, ...]
    restored: tuple[str, ...]
    deprecated: tuple[str, ...]
    metadata_updated: tuple[str, ...]
    tenant_admin_created: bool
    tenant_admin_permissions_added: tuple[str, ...]
    tenant_admin_field_policies_changed: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(
            self.added
            or self.restored
            or self.deprecated
            or self.metadata_updated
            or self.tenant_admin_created
            or self.tenant_admin_permissions_added
            or self.tenant_admin_field_policies_changed
        )


async def sync_permission_catalog(
    tenant_session: AsyncSession,
    *,
    now: datetime,
    publisher: PolicyChangePublisher,
    tenant_id: UUID,
) -> PermissionCatalogSyncResult:
    """在当前租户事务内幂等同步权限目录、内置角色 tenant_admin 及其字段策略与权限集合（由调用方提交事务）。"""
    if now.tzinfo is None:
        raise ValueError("sync_permission_catalog 的时间参数 now 必须包含时区信息")

    await lock_policy_version(tenant_session)

    declared: dict[str, PermissionDescriptor] = {}
    for code in list_permission_codes(scope=PermissionScope.TENANT):
        descriptor = find_permission_descriptor(code)
        if descriptor is None or descriptor.scope is not PermissionScope.TENANT:
            raise RuntimeError(f"租户权限目录声明不一致：{code}")
        declared[code] = descriptor

    existing_rows = {
        row.code: (row.module, row.name, row.status)
        for row in (await tenant_session.execute(select(PermissionCatalog))).scalars().all()
    }

    added: list[str] = []
    restored: list[str] = []
    metadata_updated: list[str] = []
    if declared:
        values = [
            {
                "code": desc.code,
                "module": desc.module,
                "name": desc.name,
                "status": PermissionCatalogStatus.ACTIVE.value,
                "synced_at": now,
            }
            for desc in declared.values()
        ]
        ins = pg_insert(PermissionCatalog).values(values)
        upsert_stmt = ins.on_conflict_do_update(
            index_elements=[PermissionCatalog.code],
            set_={
                "module": ins.excluded.module,
                "name": ins.excluded.name,
                "status": PermissionCatalogStatus.ACTIVE.value,
                "synced_at": now,
            },
            where=sa.tuple_(
                PermissionCatalog.module,
                PermissionCatalog.name,
                PermissionCatalog.status,
            ).is_distinct_from(
                sa.tuple_(
                    ins.excluded.module,
                    ins.excluded.name,
                    sa.literal(PermissionCatalogStatus.ACTIVE.value),
                )
            ),
        ).returning(PermissionCatalog.code)
        touched_codes = sorted((await tenant_session.execute(upsert_stmt)).scalars().all())
        for code in touched_codes:
            prev = existing_rows.get(code)
            if prev is None:
                added.append(code)
            elif prev[2] == PermissionCatalogStatus.DEPRECATED.value:
                restored.append(code)
            else:
                metadata_updated.append(code)

    deprecate_where = [PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value]
    if declared:
        deprecate_where.append(PermissionCatalog.code.not_in(tuple(declared)))
    deprecate_stmt = (
        sa.update(PermissionCatalog)
        .where(*deprecate_where)
        .values(
            status=PermissionCatalogStatus.DEPRECATED.value,
            synced_at=now,
        )
        .returning(PermissionCatalog.code)
    )
    deprecated = tuple(sorted((await tenant_session.execute(deprecate_stmt)).scalars().all()))

    role_ins = (
        pg_insert(Role)
        .values(
            id=uuid4(),
            code=TENANT_ADMIN_ROLE_CODE,
            name=TENANT_ADMIN_ROLE_NAME,
            description=None,
            parent_role_id=None,
            is_builtin=True,
            data_scope_type=TenantDataScopeType.ALL.value,
            version=1,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Role.code])
        .returning(Role.id)
    )
    inserted_role_id = (await tenant_session.execute(role_ins)).scalar_one_or_none()
    tenant_admin_created = inserted_role_id is not None

    admin_role = (
        await tenant_session.execute(
            select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE).execution_options(populate_existing=True)
        )
    ).scalar_one()
    if (
        not admin_role.is_builtin
        or admin_role.data_scope_type != TenantDataScopeType.ALL.value
        or admin_role.parent_role_id is not None
    ):
        raise RuntimeError("内置角色 tenant_admin 属性被异常篡改：必须为无上级的内置角色且数据范围为 all")

    changed_fields: list[str] = []
    if FIELD_CATALOG:
        fp_values = [
            {
                "role_id": admin_role.id,
                "field_key": field_key,
                "level": FieldPolicyLevel.PLAIN.value,
            }
            for field_key in sorted(FIELD_CATALOG)
        ]
        fp_ins = pg_insert(RoleFieldPolicy).values(fp_values)
        fp_stmt = fp_ins.on_conflict_do_update(
            index_elements=[RoleFieldPolicy.role_id, RoleFieldPolicy.field_key],
            set_={"level": FieldPolicyLevel.PLAIN.value},
            where=RoleFieldPolicy.level != FieldPolicyLevel.PLAIN.value,
        ).returning(RoleFieldPolicy.field_key)
        changed_fields = sorted((await tenant_session.execute(fp_stmt)).scalars().all())

    perm_stmt = (
        pg_insert(RolePermission)
        .from_select(
            ["role_id", "permission_code"],
            select(
                sa.literal(admin_role.id, type_=sa.Uuid(as_uuid=True)),
                PermissionCatalog.code,
            ).where(PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value),
        )
        .on_conflict_do_nothing(index_elements=[RolePermission.role_id, RolePermission.permission_code])
        .returning(RolePermission.permission_code)
    )
    added_admin_perms = tuple(sorted((await tenant_session.execute(perm_stmt)).scalars().all()))

    result = PermissionCatalogSyncResult(
        added=tuple(added),
        restored=tuple(restored),
        deprecated=deprecated,
        metadata_updated=tuple(metadata_updated),
        tenant_admin_created=tenant_admin_created,
        tenant_admin_permissions_added=added_admin_perms,
        tenant_admin_field_policies_changed=tuple(changed_fields),
    )
    if result.changed:
        new_version = await bump_policy_version(
            tenant_session,
            tenant_id=tenant_id,
            publisher=publisher,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSION_CATALOG_SYNCED,
            actor_type=TenantAuditActorType.SYSTEM,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="permission_catalog",
            target_id=None,
            detail={
                "added_count": len(result.added),
                "restored_count": len(result.restored),
                "deprecated_count": len(result.deprecated),
                "metadata_updated_count": len(result.metadata_updated),
                "tenant_admin_created": result.tenant_admin_created,
                "tenant_admin_permission_added_count": len(result.tenant_admin_permissions_added),
                "policy_version": new_version,
            },
        )
    return result


async def assign_initial_tenant_admin(
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
    root_department_id: UUID,
    publisher: PolicyChangePublisher,
    tenant_id: UUID,
    created_at: datetime | None = None,
) -> bool:
    """为租户初始管理员幂等分配“根部门域 + tenant_admin”（返回是否实际新增了分配行）。"""
    await lock_policy_version(tenant_session)

    admin_role = (
        await tenant_session.execute(
            select(Role).where(
                Role.code == TENANT_ADMIN_ROLE_CODE,
                Role.is_builtin.is_(True),
            )
        )
    ).scalar_one_or_none()
    if admin_role is None:
        raise RuntimeError("内置租户管理员角色不存在，无法完成初始管理员授权")

    system_emp_id = (
        await tenant_session.execute(select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value))
    ).scalar_one_or_none()
    if system_emp_id is None:
        raise RuntimeError("租户内置系统用户不存在，无法完成初始管理员授权")

    values: dict[str, object] = {
        "id": uuid4(),
        "employee_id": employee_id,
        "role_id": admin_role.id,
        "department_id": root_department_id,
        "created_by_employee_id": system_emp_id,
    }
    if created_at is not None:
        if created_at.tzinfo is None:
            raise ValueError("created_at 若传入则必须包含时区信息")
        values["created_at"] = created_at

    stmt = (
        pg_insert(EmployeeRoleAssignment)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_employee_role_assignments_emp_role_dept")
        .returning(EmployeeRoleAssignment.id)
    )
    inserted_id = (await tenant_session.execute(stmt)).scalar_one_or_none()
    if inserted_id is not None:
        await bump_policy_version(
            tenant_session,
            tenant_id=tenant_id,
            publisher=publisher,
        )
        return True
    return False


__all__ = [
    "TENANT_ADMIN_ROLE_CODE",
    "TENANT_ADMIN_ROLE_NAME",
    "PermissionCatalogSyncResult",
    "assign_initial_tenant_admin",
    "sync_permission_catalog",
]
