from collections.abc import MutableMapping
from typing import Literal

from sqlalchemy.schema import SchemaItem

from app.db.alembic_env import run_migrations
from app.db.audit_partitioning import is_audit_partition_table_name
from app.db.platform.base import PlatformBase
from app.db.platform.models import load_platform_models

_PROCRASTINATE_TABLE_PREFIX = "procrastinate_"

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


def _is_excluded_table_name(table_name: str | None) -> bool:
    return bool(
        table_name and (table_name.startswith(_PROCRASTINATE_TABLE_PREFIX) or is_audit_partition_table_name(table_name))
    )


def _include_name(
    name: str | None,
    type_: _AlembicObjectType,
    parent_names: MutableMapping[_ParentNameKey, str | None],
) -> bool:
    """排除 procrastinate_* 官方表与审计 _pYYYYMM 月分区及其附属对象，不误滤业务表列。"""
    if type_ == "table":
        return not _is_excluded_table_name(name)
    return not _is_excluded_table_name(parent_names.get("table_name"))


def _include_object(
    obj: SchemaItem,
    name: str | None,
    type_: _AlembicObjectType,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    """仅按所属表身份排除 procrastinate_* 表与审计分区，绝不排除业务表对象。"""
    _ = (reflected, compare_to)
    if type_ == "table":
        return not _is_excluded_table_name(name)
    parent_table = getattr(obj, "table", None)
    parent_table_name = getattr(parent_table, "name", None)
    return not _is_excluded_table_name(parent_table_name if isinstance(parent_table_name, str) else None)


load_platform_models()
run_migrations(
    PlatformBase.metadata,
    include_object=_include_object,
    include_name=_include_name,
)
