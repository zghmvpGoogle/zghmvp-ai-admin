from collections.abc import MutableMapping
from typing import Literal

from alembic import context
from sqlalchemy import Connection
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


def _check_attachment_retention(conn: Connection) -> None:
    # ADR 0012 要求已合入的修订只增不改。在执行 e23456789abc 前拦住缺少平台配置的文件释放，
    # 避免直接运行 Alembic 时把平台配置当成 30 天。空库开通和不涉及这些文件的升级无需注入。
    if context.config.attributes.get("deleted_attachment_days") is not None:
        return
    migration = context.get_context()
    target = migration.opts.get("destination_rev")
    if not isinstance(target, str) or target.startswith("-"):
        return
    if conn.exec_driver_sql("SELECT to_regclass('stored_files')").scalar_one() is None:
        return
    assert migration.script is not None
    pending = migration.script.iterate_revisions(target, migration.get_current_revision(), implicit_base=True)
    if not any(step.revision == "e23456789abc" for step in pending):
        return
    if conn.exec_driver_sql("""
        SELECT EXISTS (SELECT FROM stored_files WHERE status = 'bound' AND (
            bound_object_type IN ('assessment_formula_version', 'assessment_run_batch', 'assessment_scheme')
            OR (bound_object_type = 'export_job' AND bound_object_id IN
                (SELECT id::text FROM export_jobs WHERE source_key = 'assessments.results'))
        ))
    """).scalar_one():
        raise RuntimeError("缺少平台附件留存天数，请通过 python -m app.cli tenants migrate 升级租户库")


load_tenant_models()
run_migrations(
    TenantBase.metadata,
    include_object=_include_object,
    include_name=_include_name,
    preflight=_check_attachment_retention,
)
