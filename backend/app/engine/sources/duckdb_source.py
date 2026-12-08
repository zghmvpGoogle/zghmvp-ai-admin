"""零外网沙箱 DuckDB 聚合与只读 PostgreSQL 白名单表提取模块。

安全不变量：
1. DuckDB 内存连接强制开启 enable_external_access=False，禁止 SQL 读取宿主机文件或在线下载扩展；
2. 仅允许执行单条只读 SELECT / WITH 查询语句；
3. 从外部只读 PostgreSQL 提取时，仅允许查询位于 allowed_tables 白名单且通过标识符正则校验的表与列。
"""

from __future__ import annotations

import re
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from typing import Final

import duckdb
import polars as pl
import psycopg
from psycopg import sql as pg_sql
from pydantic import BaseModel, ConfigDict, Field

from app.engine.formulas.models import IDENTIFIER_PATTERN

_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(IDENTIFIER_PATTERN)
_SQL_COMMENT_LINE_RE: Final[re.Pattern[str]] = re.compile(r"--[^\n]*")
_SQL_COMMENT_BLOCK_RE: Final[re.Pattern[str]] = re.compile(r"/\*.*?\*/", re.DOTALL)
_SQL_SINGLE_QUOTED_RE: Final[re.Pattern[str]] = re.compile(r"'(?:''|[^'])*'")
_FORBIDDEN_SQL_KEYWORDS: Final[tuple[str, ...]] = (
    "attach",
    "detach",
    "copy",
    "export",
    "import",
    "install",
    "load",
    "pragma",
    "call",
    "create",
    "drop",
    "alter",
    "insert",
    "update",
    "delete",
    "merge",
    "truncate",
    "grant",
    "revoke",
    "set",
    "reset",
    "checkpoint",
    "vacuum",
)
_FORBIDDEN_SQL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:" + "|".join(_FORBIDDEN_SQL_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


class DuckDBSourceError(ValueError):
    """沙箱 DuckDB 聚合或只读业务库提取失败时抛出的业务异常（消息为简体中文）。"""


class PgTableExtractSpec(BaseModel):
    """从外部只读 PostgreSQL 提取单张白名单表的列清单声明。"""

    model_config = ConfigDict(extra="forbid")

    table_name: str = Field(pattern=IDENTIFIER_PATTERN, description="业务库表名（须在白名单中）")
    columns: list[str] = Field(min_length=1, description="提取的列名清单")
    alias: str | None = Field(default=None, pattern=IDENTIFIER_PATTERN, description="注册进 DuckDB 时的视图名")

    @property
    def duckdb_table_name(self) -> str:
        return self.alias or self.table_name


class _ArrowStreamAdapter:
    """将 Polars DataFrame 经 Arrow C Stream PyCapsule 零拷贝暴露给 DuckDB（无需 pyarrow）。"""

    __slots__ = ("_frame",)

    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def __arrow_c_stream__(self, requested_schema: object | None = None) -> object:
        return self._frame.__arrow_c_stream__(requested_schema)


def _assert_safe_identifier(name: str, *, label: str) -> str:
    clean = name.strip()
    if _IDENTIFIER_RE.fullmatch(clean) is None:
        raise DuckDBSourceError(f"{label}不是合法 SQL 标识符：{name!r}")
    return clean


def _validate_readonly_aggregation_sql(raw_sql: str) -> str:
    """校验聚合 SQL 仅为单条只读 SELECT / WITH 查询，阻断多语句与写/外部访问指令。"""
    cleaned = raw_sql.strip()
    if not cleaned:
        raise DuckDBSourceError("聚合 SQL 不能为空")

    stripped_comments = _SQL_COMMENT_BLOCK_RE.sub(" ", _SQL_COMMENT_LINE_RE.sub(" ", cleaned))
    without_literals = _SQL_SINGLE_QUOTED_RE.sub("''", stripped_comments).strip()
    normalized_tail = without_literals.rstrip(";").strip()
    if ";" in normalized_tail:
        raise DuckDBSourceError("聚合 SQL 仅允许单条查询语句，禁止包含分号分隔的多语句")

    lowered = normalized_tail.lower()
    if not lowered.startswith(("select ", "select\n", "with ", "with\n")):
        raise DuckDBSourceError("聚合 SQL 必须以 SELECT 或 WITH 开头（仅允许只读查询）")

    match = _FORBIDDEN_SQL_RE.search(normalized_tail)
    if match is not None:
        raise DuckDBSourceError(f"聚合 SQL 包含禁止的非只读或外部访问关键字：{match.group(0).upper()}")

    return cleaned.rstrip(";").strip()


@contextmanager
def open_sandboxed_duckdb() -> Generator[duckdb.DuckDBPyConnection]:
    """打开内存态、禁外部访问的沙箱 DuckDB 连接（零宿主机文件访问、零联网扩展加载）。"""
    con = duckdb.connect(":memory:", config={"enable_external_access": False})
    try:
        yield con
    finally:
        con.close()


def _normalize_pg_cell(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    return value


def extract_tables_from_readonly_pg(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    table_specs: Sequence[PgTableExtractSpec],
) -> dict[str, pl.DataFrame]:
    """从已验证的只读 PostgreSQL 连接提取白名单表的指定列，返回表名到 Polars DataFrame 的映射。"""
    safe_schema = _assert_safe_identifier(schema_name, label="Schema 名称")
    allowset = {_assert_safe_identifier(tbl, label="白名单表名") for tbl in allowed_tables}
    if not allowset:
        raise DuckDBSourceError("数据源未配置任何白名单表，已拒绝提取")

    extracted: dict[str, pl.DataFrame] = {}
    for spec in table_specs:
        table_name = _assert_safe_identifier(spec.table_name, label="提取表名")
        if table_name not in allowset:
            raise DuckDBSourceError(f"目标表「{table_name}」不在数据源允许的白名单内，已拒绝访问")
        cols = [_assert_safe_identifier(col, label="提取列名") for col in spec.columns]
        query = pg_sql.SQL("SELECT {fields} FROM {schema}.{table}").format(
            fields=pg_sql.SQL(", ").join(pg_sql.Identifier(col) for col in cols),
            schema=pg_sql.Identifier(safe_schema),
            table=pg_sql.Identifier(table_name),
        )
        with pg_conn.cursor() as cur:
            cur.execute(query)
            raw_rows = cur.fetchall()

        if raw_rows:
            col_data: dict[str, list[object]] = {
                col: [_normalize_pg_cell(row[idx]) for row in raw_rows] for idx, col in enumerate(cols)
            }
            frame = pl.DataFrame(col_data)
        else:
            frame = pl.DataFrame({col: pl.Series(col, [], dtype=pl.Null) for col in cols})
        extracted[spec.duckdb_table_name] = frame

    return extracted


def extract_and_aggregate(
    *,
    aggregation_sql: str,
    effective_month: str,
    tables: Mapping[str, pl.DataFrame] | None = None,
    pg_conn: psycopg.Connection[tuple[object, ...]] | None = None,
    schema_name: str = "public",
    allowed_tables: Sequence[str] = (),
    pg_table_specs: Sequence[PgTableExtractSpec] = (),
    extra_params: Mapping[str, object] | None = None,
) -> pl.DataFrame:
    """在零外网沙箱 DuckDB 中注册来源表并执行只读月度关联聚合 SQL，零拷贝返回 Polars DataFrame。"""
    safe_sql = _validate_readonly_aggregation_sql(aggregation_sql)
    registered_frames: dict[str, pl.DataFrame] = {}

    if pg_conn is not None and pg_table_specs:
        pg_frames = extract_tables_from_readonly_pg(
            pg_conn,
            schema_name=schema_name,
            allowed_tables=allowed_tables,
            table_specs=pg_table_specs,
        )
        registered_frames.update(pg_frames)

    if tables is not None:
        for view_name, frame in tables.items():
            safe_view = _assert_safe_identifier(view_name, label="注册视图名")
            registered_frames[safe_view] = frame

    all_params: dict[str, object] = {"effective_month": effective_month}
    if extra_params is not None:
        all_params.update(extra_params)
    used_params = {k: v for k, v in all_params.items() if re.search(rf"\${re.escape(k)}\b", safe_sql)}

    try:
        with open_sandboxed_duckdb() as con:
            for view_name, frame in registered_frames.items():
                con.register(view_name, _ArrowStreamAdapter(frame))
            relation = con.sql(safe_sql, params=used_params) if used_params else con.sql(safe_sql)
            if relation is None:
                raise DuckDBSourceError("聚合 SQL 未返回查询结果集")
            return pl.DataFrame(relation)
    except DuckDBSourceError:
        raise
    except duckdb.PermissionException as exc:
        raise DuckDBSourceError(f"沙箱安全策略拦截了外部访问操作：{exc}") from None
    except duckdb.Error as exc:
        raise DuckDBSourceError(f"DuckDB 聚合查询执行失败：{exc}") from None
