"""数据集字段结构与基础读权元数据辅助模块（供 scope_verify、derived_storage 与 validation 共享，无环依赖）。"""

from __future__ import annotations

from app.auth import TenantContext
from app.auth.analysis_access import EffectiveDatasetAccess
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permissions import (
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.modules.analysis.schemas import (
    Classification,
    DatasetDefinition,
    DerivedBinding,
    ExternalBinding,
    FieldMeta,
    FileBinding,
)

DATASET_OBJECT = ObjectGrantObjectType.ANALYSIS_DATASET

_READ = {
    "employees": USER_EMPLOYEE_READ,
    "departments": ORG_DEPARTMENT_READ,
    "external": ANALYSIS_DATASET_READ,
    "file": ANALYSIS_DATASET_READ,
    "derived": ANALYSIS_DATASET_READ,
}

# 人员键只用于去重，姓名、工号、联系方式等均不进入可选字段。
BUILTIN_FIELDS: dict[str, dict[str, Classification]] = {
    "employees": {"department_name": "dimension"},
    "departments": {"name": "dimension"},
}


def has_permission(ctx: TenantContext, permission: str) -> bool:
    return not ctx.is_support_session and ctx.grants.has_permission_anywhere(permission)


def all_columns_for_definition(definition: DatasetDefinition) -> list[str]:
    if definition.external:
        return list(definition.external.columns)
    if definition.file:
        return list(definition.file.columns)
    if definition.derived:
        return list(definition.derived.columns)
    return list(BUILTIN_FIELDS[definition.kind])


def file_fields_for_binding(
    binding: FileBinding | DerivedBinding,
    *,
    policy_access: EffectiveDatasetAccess | None = None,
) -> dict[str, Classification]:
    base = dict(binding.columns)
    if policy_access is None or policy_access.uses_legacy_object_grants:
        return base
    visible: dict[str, Classification] = {}
    for col, cls in base.items():
        lvl = policy_access.field_levels.get(col, FieldPolicyLevel.PLAIN)
        if lvl is FieldPolicyLevel.HIDE:
            continue
        visible[col] = "dimension" if lvl is FieldPolicyLevel.MASK else cls
    return visible


def external_fields_for_binding(
    binding: ExternalBinding,
    *,
    policy_access: EffectiveDatasetAccess | None = None,
) -> dict[str, Classification]:
    base: dict[str, Classification]
    if not binding.person_related:
        base = dict(binding.columns)
    else:
        # 部门取自系统主部门，不信任外表自报的部门名称或其他维度。
        base = {**{k: v for k, v in binding.columns.items() if v == "measure"}, "department_name": "dimension"}
    if policy_access is None or policy_access.uses_legacy_object_grants:
        return base
    visible: dict[str, Classification] = {}
    for col, cls in base.items():
        lvl = policy_access.field_levels.get(col, FieldPolicyLevel.PLAIN)
        if lvl is FieldPolicyLevel.HIDE:
            continue
        # 脱敏字段变为受控字符串，度量降级为维度以防数值运算或原值泄露。
        visible[col] = "dimension" if lvl is FieldPolicyLevel.MASK else cls
    return visible


def builtin_fields_for_kind(
    kind: str,
    *,
    policy_access: EffectiveDatasetAccess | None = None,
) -> dict[str, Classification]:
    base = dict(BUILTIN_FIELDS[kind])
    if policy_access is None or policy_access.uses_legacy_object_grants:
        return base
    visible: dict[str, Classification] = {}
    for col, cls in base.items():
        lvl = policy_access.field_levels.get(col, FieldPolicyLevel.PLAIN)
        if lvl is FieldPolicyLevel.HIDE:
            continue
        visible[col] = "dimension" if lvl is FieldPolicyLevel.MASK else cls
    return visible


def visible_fields_for_definition(
    definition: DatasetDefinition,
    *,
    policy_access: EffectiveDatasetAccess | None = None,
) -> dict[str, Classification]:
    if definition.external:
        return external_fields_for_binding(definition.external, policy_access=policy_access)
    if definition.file:
        return file_fields_for_binding(definition.file, policy_access=policy_access)
    if definition.derived:
        return file_fields_for_binding(definition.derived, policy_access=policy_access)
    return builtin_fields_for_kind(definition.kind, policy_access=policy_access)


def field_metadata_for_definition(
    definition: DatasetDefinition,
    visible_fields: dict[str, Classification],
) -> dict[str, FieldMeta]:
    declared: dict[str, FieldMeta] = {}
    if definition.external:
        declared = dict(definition.external.field_metadata)
    elif definition.file:
        declared = dict(definition.file.field_metadata)
    elif definition.derived:
        declared = dict(definition.derived.field_metadata)
    result: dict[str, FieldMeta] = {}
    for col, role in visible_fields.items():
        if col in declared:
            meta = declared[col]
            result[col] = FieldMeta(field_id=meta.field_id, label=meta.label, role=role)
        else:
            default_label = "部门" if col == "department_name" else ("部门名称" if col == "name" else col)
            result[col] = FieldMeta(field_id=col, label=default_label, role=role)
    return result


def readable(
    ctx: TenantContext,
    definition: DatasetDefinition,
    *,
    policy_access: EffectiveDatasetAccess | None = None,
) -> bool:
    if not has_permission(ctx, _READ[definition.kind]):
        return False
    if definition.kind == "employees" and not has_permission(ctx, ORG_DEPARTMENT_READ):
        return False
    if definition.kind in {"file", "derived"}:
        return True
    if binding := definition.external:
        if binding.employee_no_column and not has_permission(ctx, USER_EMPLOYEE_READ):
            return False
        if not binding.person_related and not binding.department_id_column:
            needs_dept_perm = policy_access is not None and (
                policy_access.uses_legacy_object_grants or policy_access.requires_department_domain
            )
        else:
            needs_dept_perm = (
                binding.person_related
                or policy_access is None
                or policy_access.uses_legacy_object_grants
                or policy_access.requires_department_domain
            )
        if needs_dept_perm and not has_permission(ctx, ORG_DEPARTMENT_READ):
            return False
    return True
