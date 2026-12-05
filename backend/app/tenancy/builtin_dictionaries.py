"""租户内置数据字典声明与幂等同步底座（开通第 3 步与逐库迁移后自动执行）。

不注册为 AI 工具：内置字典同步属于租户库初始化与迁移运维原语，严禁开放给 AI 智能体调用。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.tenant.dictionaries import (
    DictionaryItem,
    DictionaryItemColor,
    DictionaryStatus,
    DictionaryType,
)


@dataclass(frozen=True, slots=True)
class BuiltinDictionaryItemSpec:
    """内置数据字典项代码声明。"""

    value: str
    label: str
    color: DictionaryItemColor = DictionaryItemColor.DEFAULT
    sort_order: int = 1
    remark: str | None = None


@dataclass(frozen=True, slots=True)
class BuiltinDictionaryTypeSpec:
    """内置数据字典类型代码声明。"""

    code: str
    name: str
    description: str
    sort_order: int
    items: tuple[BuiltinDictionaryItemSpec, ...]


BUILTIN_DICTIONARIES: Final[tuple[BuiltinDictionaryTypeSpec, ...]] = (
    BuiltinDictionaryTypeSpec(
        code="member_status",
        name="成员状态",
        description="租户成员在工作区内的启用与停用状态",
        sort_order=1,
        items=(
            BuiltinDictionaryItemSpec(
                value="active",
                label="正常",
                color=DictionaryItemColor.SUCCESS,
                sort_order=1,
            ),
            BuiltinDictionaryItemSpec(
                value="disabled",
                label="已停用",
                color=DictionaryItemColor.DEFAULT,
                sort_order=2,
            ),
        ),
    ),
    BuiltinDictionaryTypeSpec(
        code="notification_level",
        name="提醒级别",
        description="站内消息与业务通知的提醒级别",
        sort_order=2,
        items=(
            BuiltinDictionaryItemSpec(
                value="urgent",
                label="紧急",
                color=DictionaryItemColor.DANGER,
                sort_order=1,
            ),
            BuiltinDictionaryItemSpec(
                value="important",
                label="重要",
                color=DictionaryItemColor.WARNING,
                sort_order=2,
            ),
            BuiltinDictionaryItemSpec(
                value="banner",
                label="横幅",
                color=DictionaryItemColor.ACCENT,
                sort_order=3,
            ),
            BuiltinDictionaryItemSpec(
                value="normal",
                label="普通",
                color=DictionaryItemColor.DEFAULT,
                sort_order=4,
            ),
            BuiltinDictionaryItemSpec(
                value="silent",
                label="静默",
                color=DictionaryItemColor.DEFAULT,
                sort_order=5,
            ),
        ),
    ),
)


@dataclass(frozen=True, slots=True)
class BuiltinDictionarySyncResult:
    """内置字典同步统计结果。"""

    synced_types: int
    synced_items: int
    deleted_types: int
    deleted_items: int


# 不注册为 AI 工具：内置字典同步由租户开通第 3 步与逐库迁移器自动调用。
async def sync_builtin_dictionaries(
    tenant_session: AsyncSession,
    *,
    declarations: Sequence[BuiltinDictionaryTypeSpec] | None = None,
    now: datetime | None = None,
) -> BuiltinDictionarySyncResult:
    """按代码声明幂等 upsert 内置字典类型与字典项，并物理删除已从声明中移除的内置对象（不自行 commit）。"""
    effective_now = datetime.now(UTC) if now is None else now
    if effective_now.tzinfo is None:
        raise ValueError("sync_builtin_dictionaries 的时间参数 now 必须包含时区信息")

    specs = tuple(BUILTIN_DICTIONARIES if declarations is None else declarations)
    declared_type_codes = {spec.code for spec in specs}

    existing_builtin_types = list(
        (
            await tenant_session.execute(
                select(DictionaryType)
                .where(DictionaryType.is_builtin.is_(True))
                .order_by(DictionaryType.code.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    deleted_types = 0
    deleted_items = 0

    # 1) 删除已从声明中移除的内置类型（先删其字典项以遵守 RESTRICT 外键）
    removed_type_ids = [t.id for t in existing_builtin_types if t.code not in declared_type_codes]
    if removed_type_ids:
        res_del_items = await tenant_session.execute(
            delete(DictionaryItem).where(DictionaryItem.type_id.in_(removed_type_ids))
        )
        deleted_items += int(getattr(res_del_items, "rowcount", 0) or 0)
        res_del_types = await tenant_session.execute(
            delete(DictionaryType).where(DictionaryType.id.in_(removed_type_ids))
        )
        deleted_types += int(getattr(res_del_types, "rowcount", 0) or 0)
        await tenant_session.flush()

    existing_by_code = {t.code: t for t in existing_builtin_types if t.code in declared_type_codes}
    synced_types = 0
    synced_items = 0

    # 2) 幂等同步每个内置类型及其字典项
    for spec in specs:
        type_row = existing_by_code.get(spec.code)
        if type_row is None:
            type_row = DictionaryType(
                code=spec.code,
                name=spec.name,
                description=spec.description,
                status=DictionaryStatus.ENABLED.value,
                is_builtin=True,
                sort_order=spec.sort_order,
                version=1,
                created_at=effective_now,
                updated_at=effective_now,
            )
            tenant_session.add(type_row)
            await tenant_session.flush()
            synced_types += 1
        else:
            changed = (
                type_row.name != spec.name
                or type_row.description != spec.description
                or type_row.status != DictionaryStatus.ENABLED.value
                or type_row.sort_order != spec.sort_order
                or not type_row.is_builtin
            )
            if changed:
                type_row.name = spec.name
                type_row.description = spec.description
                type_row.status = DictionaryStatus.ENABLED.value
                type_row.is_builtin = True
                type_row.sort_order = spec.sort_order
                type_row.updated_at = effective_now
                await tenant_session.flush()
                synced_types += 1

        declared_values = {item_spec.value for item_spec in spec.items}
        existing_items = list(
            (
                await tenant_session.execute(
                    select(DictionaryItem)
                    .where(DictionaryItem.type_id == type_row.id)
                    .order_by(DictionaryItem.value.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )

        # 删除该内置类型下不再声明的内置项
        removed_item_ids = [item.id for item in existing_items if item.is_builtin and item.value not in declared_values]
        if removed_item_ids:
            await tenant_session.execute(delete(DictionaryItem).where(DictionaryItem.id.in_(removed_item_ids)))
            deleted_items += len(removed_item_ids)
            await tenant_session.flush()

        existing_items_by_value = {item.value: item for item in existing_items if item.id not in set(removed_item_ids)}
        for item_spec in spec.items:
            item_row = existing_items_by_value.get(item_spec.value)
            if item_row is None:
                tenant_session.add(
                    DictionaryItem(
                        type_id=type_row.id,
                        value=item_spec.value,
                        label=item_spec.label,
                        color=item_spec.color.value,
                        status=DictionaryStatus.ENABLED.value,
                        remark=item_spec.remark,
                        is_builtin=True,
                        sort_order=item_spec.sort_order,
                        version=1,
                        created_at=effective_now,
                        updated_at=effective_now,
                    )
                )
                synced_items += 1
            else:
                item_changed = (
                    item_row.label != item_spec.label
                    or item_row.color != item_spec.color.value
                    or item_row.status != DictionaryStatus.ENABLED.value
                    or item_row.remark != item_spec.remark
                    or item_row.sort_order != item_spec.sort_order
                    or not item_row.is_builtin
                )
                if item_changed:
                    item_row.label = item_spec.label
                    item_row.color = item_spec.color.value
                    item_row.status = DictionaryStatus.ENABLED.value
                    item_row.remark = item_spec.remark
                    item_row.is_builtin = True
                    item_row.sort_order = item_spec.sort_order
                    item_row.updated_at = effective_now
                    synced_items += 1

        await tenant_session.flush()

    return BuiltinDictionarySyncResult(
        synced_types=synced_types,
        synced_items=synced_items,
        deleted_types=deleted_types,
        deleted_items=deleted_items,
    )


__all__ = [
    "BUILTIN_DICTIONARIES",
    "BuiltinDictionaryItemSpec",
    "BuiltinDictionarySyncResult",
    "BuiltinDictionaryTypeSpec",
    "sync_builtin_dictionaries",
]
