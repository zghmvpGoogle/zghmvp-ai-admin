from collections.abc import MutableMapping
from typing import Literal

from sqlalchemy.schema import SchemaItem

from app.db.alembic_env import run_migrations
from app.db.audit_partitioning import is_audit_partition_table_name
from app.db.tenant.base import TenantBase
from app.db.tenant.models import load_tenant_models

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


def _include_name(
    name: str | None,
    type_: _AlembicObjectType,
    parent_names: MutableMapping[_ParentNameKey, str | None],
) -> bool:
    """过滤租户审计留存类子父表及 _pYYYYMM 月分区，alembic check 只比较顶层父表。"""
    if type_ == "table":
        return not is_audit_partition_table_name(name)
    return not is_audit_partition_table_name(parent_names.get("table_name"))


def _include_object(
    obj: SchemaItem,
    name: str | None,
    type_: _AlembicObjectType,
    reflected: bool,
    compare_to: SchemaItem | None,
) -> bool:
    _ = (reflected, compare_to)
    if type_ == "table":
        return not is_audit_partition_table_name(name)
    parent_table = getattr(obj, "table", None)
    parent_table_name = getattr(parent_table, "name", None)
    return not is_audit_partition_table_name(parent_table_name if isinstance(parent_table_name, str) else None)


load_tenant_models()
run_migrations(
    TenantBase.metadata,
    include_object=_include_object,
    include_name=_include_name,
)
