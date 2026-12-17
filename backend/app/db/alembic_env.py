"""两套迁移树共用的 env.py 执行逻辑。"""

from collections.abc import Callable

from alembic import context
from alembic.runtime.environment import IncludeNameFn, IncludeObjectFn
from sqlalchemy import Connection, MetaData, create_engine
from sqlalchemy.pool import NullPool


def run_migrations(
    target_metadata: MetaData,
    *,
    include_object: IncludeObjectFn | None = None,
    include_name: IncludeNameFn | None = None,
    preflight: Callable[[Connection], None] | None = None,
) -> None:
    if context.is_offline_mode():
        raise RuntimeError("不支持离线（--sql）迁移")
    connection = context.config.attributes.get("connection")
    if isinstance(connection, Connection):
        _run(connection, target_metadata, include_object=include_object, include_name=include_name, preflight=preflight)
        return
    if connection is not None:
        raise TypeError("config.attributes['connection'] 必须是 SQLAlchemy Connection")
    db_url = context.get_x_argument(as_dictionary=True).get("db_url")
    if not db_url:
        raise RuntimeError("未指定数据库：用 -x db_url=... 指定，或由迁移编排代码注入 connection")
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            _run(conn, target_metadata, include_object=include_object, include_name=include_name, preflight=preflight)
    finally:
        engine.dispose()


def _run(
    connection: Connection,
    target_metadata: MetaData,
    *,
    include_object: IncludeObjectFn | None = None,
    include_name: IncludeNameFn | None = None,
    preflight: Callable[[Connection], None] | None = None,
) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        include_name=include_name,
    )
    with context.begin_transaction():
        if preflight is not None:
            preflight(connection)
        context.run_migrations()
