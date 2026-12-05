"""PostgreSQL 管理库级安全注释读写与强制删库共享原语。

统一使用 `psycopg.sql.Identifier` / `psycopg.sql.Literal` 安全转义标识符与注释文本，禁止原始 f-string 拼接。
不注册为 AI 工具：本模块仅用于开发与测试基础设施数据库生命周期管理，严禁开放给 AI 智能体调用。
"""

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

type _PgConn = psycopg.Connection[tuple[object, ...]]


def to_psycopg_dsn(url: URL | str) -> str:
    """将 SQLAlchemy 连接地址安全转换为 psycopg 原生连接串。"""
    parsed = make_url(url) if isinstance(url, str) else url
    return parsed.set(drivername="postgresql").render_as_string(hide_password=False)


def lookup_database_and_comment(conn: _PgConn, db_name: str) -> tuple[bool, str | None]:
    """原子查询目标数据库是否存在及其共享目录注释（shobj_description）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return False, None
    comment = row[0]
    return True, comment if isinstance(comment, str) else None


def lookup_database_comment(conn: _PgConn, db_name: str) -> str | None:
    """查询目标数据库的 COMMENT ON DATABASE 注释；库不存在或无注释时返回 None。"""
    _, comment = lookup_database_and_comment(conn, db_name)
    return comment


def set_database_comment(conn: _PgConn, db_name: str, comment: str | None) -> None:
    """通过安全标识符设置或清空目标数据库的 COMMENT ON DATABASE。"""
    with conn.cursor() as cur:
        if comment is None:
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS NULL").format(sql.Identifier(db_name)))
        else:
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(sql.Identifier(db_name), sql.Literal(comment)))


def drop_database_force(conn: _PgConn, db_name: str) -> None:
    """通过安全标识符幂等强制删除目标数据库（DROP DATABASE IF EXISTS ... WITH (FORCE)）。"""
    with conn.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
