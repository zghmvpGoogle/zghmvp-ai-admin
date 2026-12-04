"""敏感字段目录声明、级别比较与脱敏降级处理。"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

type FieldMaskFn = Callable[[str], str]

FIELD_EMPLOYEE_PHONE: Final[str] = "user.employee.phone"


class FieldPolicyLevel(StrEnum):
    """敏感字段可见级别，严格有序：plain > mask > hide。"""

    PLAIN = "plain"
    MASK = "mask"
    HIDE = "hide"


FIELD_LEVEL_RANK: Final[Mapping[FieldPolicyLevel, int]] = MappingProxyType(
    {FieldPolicyLevel.HIDE: 0, FieldPolicyLevel.MASK: 1, FieldPolicyLevel.PLAIN: 2}
)


def widest_field_level(levels: Iterable[FieldPolicyLevel]) -> FieldPolicyLevel:
    """同域多角色字段策略取最宽；未声明时默认 hide。"""
    return max(levels, key=FIELD_LEVEL_RANK.__getitem__, default=FieldPolicyLevel.HIDE)


def cap_field_level(level: FieldPolicyLevel, cap: FieldPolicyLevel) -> FieldPolicyLevel:
    """将字段级别压制到不超过指定上限。"""
    return level if FIELD_LEVEL_RANK[level] <= FIELD_LEVEL_RANK[cap] else cap


def field_deny_cap(denied_level: FieldPolicyLevel) -> FieldPolicyLevel:
    """字段拒绝规则对应的最高输出级别：拒 plain -> mask，拒 mask -> hide。"""
    if denied_level is FieldPolicyLevel.PLAIN:
        return FieldPolicyLevel.MASK
    if denied_level is FieldPolicyLevel.MASK:
        return FieldPolicyLevel.HIDE
    raise ValueError("字段拒绝规则仅允许拒绝 plain 或 mask 级别")


def degrade_field_level(level: FieldPolicyLevel, denied_level: FieldPolicyLevel) -> FieldPolicyLevel:
    """按 ADR 0014 语义应用单条字段拒绝降级。"""
    return cap_field_level(level, field_deny_cap(denied_level))


def is_field_level_at_least(current: FieldPolicyLevel, required: FieldPolicyLevel) -> bool:
    """判断当前字段级别是否不严于要求级别。"""
    return FIELD_LEVEL_RANK[current] >= FIELD_LEVEL_RANK[required]


def mask_phone(value: str) -> str:
    """手机号脱敏：11 位与 ≥ 8 位保留前 3 + **** + 后 4；更短全部替换为 *。"""
    return f"{value[:3]}****{value[-4:]}" if len(value) >= 8 else "*" * len(value)


@dataclass(frozen=True, slots=True)
class FieldDescriptor:
    """敏感字段目录声明项。"""

    key: str
    label: str
    allowed_levels: tuple[FieldPolicyLevel, ...]
    mask_fn: FieldMaskFn


FIELD_CATALOG: Final[Mapping[str, FieldDescriptor]] = MappingProxyType(
    {
        FIELD_EMPLOYEE_PHONE: FieldDescriptor(
            key=FIELD_EMPLOYEE_PHONE,
            label="手机号",
            allowed_levels=(FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK, FieldPolicyLevel.HIDE),
            mask_fn=mask_phone,
        ),
    }
)


def get_field_descriptor(
    field_key: str,
    catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG,
) -> FieldDescriptor:
    """按字段键查敏感字段声明；未知字段键立即报错。"""
    if field_key not in catalog:
        raise KeyError(f"未登记的敏感字段键：{field_key}")
    return catalog[field_key]


def list_field_descriptors(catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG) -> tuple[FieldDescriptor, ...]:
    """列出全部已声明的敏感字段。"""
    return tuple(catalog.values())


def apply_field_value(
    field_key: str,
    value: str | None,
    level: FieldPolicyLevel,
    *,
    catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG,
) -> str | None:
    """按字段策略级别处理单个敏感字段值。"""
    descriptor = get_field_descriptor(field_key, catalog)
    if level is FieldPolicyLevel.HIDE or value is None:
        return None
    return value if level is FieldPolicyLevel.PLAIN else descriptor.mask_fn(value)


def apply_field_policy_to_record(
    record: Mapping[str, object],
    field_mapping: Mapping[str, str],
    levels: Mapping[str, FieldPolicyLevel],
    *,
    catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG,
) -> dict[str, object]:
    """对一行输出中的敏感字段按该行所属域级别统一处理。"""
    result = dict(record)
    for attr_name, field_key in field_mapping.items():
        get_field_descriptor(field_key, catalog)
        if attr_name not in result:
            continue
        raw = result[attr_name]
        if raw is not None and not isinstance(raw, str):
            raise TypeError(f"敏感字段 {attr_name}（{field_key}）期望字符串或 None，实际为 {type(raw).__name__}")
        level = levels.get(field_key, FieldPolicyLevel.HIDE)
        result[attr_name] = apply_field_value(field_key, raw, level, catalog=catalog)
    return result
