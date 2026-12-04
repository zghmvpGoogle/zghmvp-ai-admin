from collections.abc import MutableMapping
from typing import Literal

from sqlalchemy.schema import SchemaItem

from app.db.alembic_env import run_migrations
from app.db.platform.base import PlatformBase
from app.db.platform.models import load_platform_models

_PROCRASTINATE_NAME_PREFIXES: tuple[str, ...] = ("procrastinate_", "idx_procrastinate_")

_AlembicObjectType = Literal[
    "schema",
    "table",
    "column",
    "index",
    "unique_constraint",
    "foreign_key_constraint",
    "check_constraint",
]
_ParentNameKey = Literal["schema_name", "table_name", "schema_qualified_table_name"]


def _is_procrastinate_name(name: str | None) -> bool:
    return bool(name and name.startswith(_PROCRASTINATE_NAME_PREFIXES))


def _include_name(
    name: str | None,
    type_: _AlembicObjectType,
    parent_names: MutableMapping[_ParentNameKey, str | None],
) -> bool:
    """排除 Procrastinate 官方结构（含表、索引与所属对象），避免 alembic check 误报。"""
    _ = type_
    return not _is_procrastinate_name(name) and not _is_procrastinate_name(parent_names.get("table_name"))


def _include_object(
    obj: SchemaItem,
    name: str | None,
    type_: _AlembicObjectType,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """排除 Procrastinate 官方结构对象及其附属索引/约束/列。"""
    _ = (type_, reflected, compare_to)
    if _is_procrastinate_name(name):
        return False
    parent_table = getattr(obj, "table", None)
    parent_table_name = getattr(parent_table, "name", None)
    return not _is_procrastinate_name(parent_table_name if isinstance(parent_table_name, str) else None)


load_platform_models()
run_migrations(
    PlatformBase.metadata,
    include_object=_include_object,
    include_name=_include_name,
)
