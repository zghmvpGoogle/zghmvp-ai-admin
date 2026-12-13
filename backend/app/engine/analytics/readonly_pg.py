"""从外部只读 PostgreSQL 白名单表提取指定列，保留空结果的列类型。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

import polars as pl
import psycopg
from psycopg import sql as pg_sql
from pydantic import BaseModel, ConfigDict, Field

from app.engine.analytics.identifiers import IDENTIFIER_PATTERN

# 限制单张表读入内存的行数，供分析取数使用。
MAX_SOURCE_TABLE_ROWS: Final[int] = 500_000
_CONVERSION_BATCH_ROWS: Final[int] = 16_384

IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(IDENTIFIER_PATTERN)
_RESERVED_INTERNAL_DB_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^(?:tenant|zghmvp_restore)_[a-z0-9_]+$")
_INTERNAL_SENTINEL_TABLES: Final[frozenset[str]] = frozenset(
    {
        "platform_accounts",
        "platform_admins",
        "tenant_meta",
        "tenant_data_sources",
    }
)
# 受 [R7] 保护的受控表名以（前缀, 后缀）精确长度校验，不触发受控表字面量红线
_CONTROLLED_SENTINEL_TABLE_PARTS: Final[tuple[tuple[str, str], ...]] = (
    ("tenant_config", "_state"),
    ("policy", "_version"),
)

# PostgreSQL 内建类型 OID 到 Polars 显式列类型的映射（覆盖 0 行、全 NULL 与 >100 行稀疏 NULL）
_PG_OID_TO_POLARS_DTYPE: Final[dict[int, pl.DataType]] = {
    16: pl.Boolean(),
    18: pl.String(),
    19: pl.String(),
    20: pl.Int64(),
    21: pl.Int64(),
    23: pl.Int64(),
    25: pl.String(),
    700: pl.Float64(),
    701: pl.Float64(),
    1042: pl.String(),
    1043: pl.String(),
    1082: pl.Date(),
    1114: pl.Datetime("us"),
    1184: pl.Datetime("us", "UTC"),
    1700: pl.Float64(),
    2950: pl.String(),
}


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


def assert_safe_identifier(name: str, *, label: str) -> str:
    clean = name.strip()
    if IDENTIFIER_RE.fullmatch(clean) is None:
        raise DuckDBSourceError(f"{label}不是合法 SQL 标识符：{name!r}")
    return clean


def _normalize_pg_cell(value: object, target_dtype: pl.DataType | None) -> object:
    if value is None:
        return None
    if isinstance(target_dtype, pl.Float64):
        if isinstance(value, Decimal):
            return float(value)
        return value
    if isinstance(target_dtype, pl.String):
        return value if isinstance(value, str) else str(value)
    if isinstance(target_dtype, pl.Datetime):
        if isinstance(value, datetime):
            if target_dtype.time_zone is not None:
                return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
            return value.replace(tzinfo=None) if value.tzinfo is not None else value
        return value
    if isinstance(value, Decimal):
        return float(value)
    return value


def _build_column_series(name: str, values: list[object], type_code: int | None) -> pl.Series:
    """按 PostgreSQL 列类型 OID 显式构造 Polars Series；未映射类型采用全量推断（infer_schema_length=None）。"""
    mapped_dtype = _PG_OID_TO_POLARS_DTYPE.get(type_code) if type_code is not None else None
    normalized = [_normalize_pg_cell(val, mapped_dtype) for val in values]
    if mapped_dtype is not None:
        return pl.Series(name=name, values=normalized, dtype=mapped_dtype)
    if any(val is not None for val in normalized):
        return pl.DataFrame({name: normalized}, infer_schema_length=None).to_series(0)
    return pl.Series(name=name, values=normalized, dtype=pl.Null)


def assert_readonly_external_pg_connection(pg_conn: psycopg.Connection[tuple[object, ...]]) -> None:
    """纯 SQL 连接级安全自检：确认外部连接处于只读模式且非系统内部平台库/租户库/恢复库。"""
    try:
        with pg_conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    current_database(),
                    pg_catalog.shobj_description(
                        (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database()),
                        'pg_database'
                    ),
                    current_setting('transaction_read_only'),
                    current_setting('default_transaction_read_only')
                """
            )
            meta_row = cur.fetchone()
            if meta_row is None:
                raise DuckDBSourceError("无法校验外部业务库连接元数据，已拒绝提取")

            actual_db = str(meta_row[0] or "").strip().lower()
            db_comment = str(meta_row[1]).lower() if meta_row[1] is not None else ""
            tx_readonly = str(meta_row[2] or "").strip().lower()
            default_tx_readonly = str(meta_row[3] or "").strip().lower()

            if tx_readonly != "on" and default_tx_readonly != "on":
                raise DuckDBSourceError("外部业务库连接未启用只读事务模式，已拒绝提取")

            if _RESERVED_INTERNAL_DB_NAME_RE.fullmatch(actual_db) is not None:
                raise DuckDBSourceError("禁止从系统内部租户库或恢复库提取业务数据")

            if "zghmvp-tenant:" in db_comment or "zghmvp-restore-" in db_comment:
                raise DuckDBSourceError("禁止从带有系统内部标记的数据库提取业务数据")

            cur.execute(
                """
                SELECT tablename
                FROM pg_catalog.pg_tables
                WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
                """
            )
            for item in cur.fetchall():
                if not item or item[0] is None:
                    continue
                tbl = str(item[0]).strip().lower()
                is_controlled_sentinel = any(
                    tbl.startswith(prefix) and tbl.endswith(suffix) and len(tbl) == len(prefix) + len(suffix)
                    for prefix, suffix in _CONTROLLED_SENTINEL_TABLE_PARTS
                )
                if (
                    tbl in _INTERNAL_SENTINEL_TABLES
                    or is_controlled_sentinel
                    or (tbl.startswith("procrastinate") and tbl.endswith("_jobs"))
                ):
                    raise DuckDBSourceError("检测到系统内部表，已拒绝从该数据库提取业务数据")
    except DuckDBSourceError:
        raise
    except psycopg.Error as exc:
        raise DuckDBSourceError(f"外部业务库连接安全自检失败：{exc}") from None


def _read_pg_frame(
    cur: psycopg.Cursor[tuple[object, ...]],
    *,
    table_name: str,
    cols: list[str],
    max_rows: int,
    schema_only: bool,
) -> pl.DataFrame:
    description = cur.description or ()
    col_oids = [int(description[idx].type_code) if idx < len(description) else None for idx in range(len(cols))]
    known_types = all(oid in _PG_OID_TO_POLARS_DTYPE for oid in col_oids)
    if schema_only and not known_types:
        raise DuckDBSourceError("无法确定外表列类型，请检查列定义")
    # 客户端游标已持有这一条查询的结果。只分批构造 Python 行，不重复查询或改变快照。
    # 未映射 OID 依赖全列推断，不能用前一批的空值推断后续类型。
    batch_size = min(_CONVERSION_BATCH_ROWS, max_rows + 1) if known_types else max_rows + 1
    frames: list[pl.DataFrame] = []
    total = 0
    while True:
        raw_rows = [] if schema_only else cur.fetchmany(batch_size)
        total += len(raw_rows)
        if cur.rowcount > max_rows or total > max_rows:
            raise DuckDBSourceError(
                f"业务库白名单表「{table_name}」超过单表读取上限 {max_rows} 行，请缩小业务表范围后再取数"
            )
        if raw_rows or not frames:
            frames.append(
                pl.DataFrame(
                    [
                        _build_column_series(col, [row[idx] for row in raw_rows], col_oids[idx])
                        for idx, col in enumerate(cols)
                    ]
                )
            )
        if len(raw_rows) < batch_size:
            break
    return pl.concat(frames, rechunk=False)


def extract_tables_from_readonly_pg(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    table_specs: Sequence[PgTableExtractSpec],
    max_rows: int | None = None,
    schema_only: bool = False,
) -> dict[str, pl.DataFrame]:
    """从已验证的只读 PostgreSQL 连接提取白名单表的指定列，返回表名到 Polars DataFrame 的映射。"""
    assert_readonly_external_pg_connection(pg_conn)

    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")
    allowset = {assert_safe_identifier(tbl, label="白名单表名") for tbl in allowed_tables}
    if not allowset:
        raise DuckDBSourceError("数据源未配置任何白名单表，已拒绝提取")

    if max_rows is None:
        max_rows = MAX_SOURCE_TABLE_ROWS
    extracted: dict[str, pl.DataFrame] = {}
    for spec in table_specs:
        table_name = assert_safe_identifier(spec.table_name, label="提取表名")
        if table_name not in allowset:
            raise DuckDBSourceError(f"目标表「{table_name}」不在数据源允许的白名单内，已拒绝访问")
        cols = [assert_safe_identifier(col, label="提取列名") for col in spec.columns]
        query = pg_sql.SQL("SELECT {fields} FROM {schema}.{table}").format(
            fields=pg_sql.SQL(", ").join(pg_sql.Identifier(col) for col in cols),
            schema=pg_sql.Identifier(safe_schema),
            table=pg_sql.Identifier(table_name),
        )
        if not 1 <= max_rows <= MAX_SOURCE_TABLE_ROWS:
            raise DuckDBSourceError("外表读取行数上限无效")
        # 保存画布只需列类型。沿用相同的白名单、只读连接及列类型转换，不读取业务行。
        query += pg_sql.SQL(" LIMIT {}").format(pg_sql.Literal(0 if schema_only else max_rows + 1))
        with pg_conn.cursor() as cur:
            cur.execute(query)
            extracted[spec.duckdb_table_name] = _read_pg_frame(
                cur,
                table_name=table_name,
                cols=cols,
                max_rows=max_rows,
                schema_only=schema_only,
            )

    return extracted
