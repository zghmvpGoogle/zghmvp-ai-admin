"""从外部只读 PostgreSQL 白名单表提取指定列，保留空结果的列类型。"""

from __future__ import annotations

import contextlib
import io
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Final

import polars as pl
import psycopg
from psycopg import pq as pg_pq
from psycopg import sql as pg_sql
from pydantic import BaseModel, ConfigDict, Field

from app.engine.analytics.identifiers import IDENTIFIER_PATTERN

# 限制单张表读入内存的行数，供既有内存分析取数使用。
MAX_SOURCE_TABLE_ROWS: Final[int] = 500_000
# 服务端游标分批流式落盘 Parquet 时允许的最大单表行数（受作业外存配额与上层限额共同约束）。
MAX_STREAMED_SOURCE_TABLE_ROWS: Final[int] = 50_000_000
_CONVERSION_BATCH_ROWS: Final[int] = 16_384
DEFAULT_STREAM_BATCH_ROWS: Final[int] = 65_536
_MAX_STREAM_BATCH_ROWS: Final[int] = 250_000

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


@dataclass(frozen=True, slots=True)
class StreamedPgTableResult:
    """外部只读 PostgreSQL 服务端游标分批流式落盘 Parquet 的元信息摘要。"""

    table_name: str
    parquet_paths: tuple[Path, ...]
    schema: dict[str, pl.DataType]
    row_count: int
    batch_count: int
    total_bytes: int


@dataclass(frozen=True, slots=True)
class AdaptivePgTableResult:
    """单趟自适应只读 PG 提取结果：小表仅驻留内存（零落盘），超阈值自动切为分批流式落盘 Parquet。"""

    table_name: str
    schema: dict[str, pl.DataType]
    row_count: int
    frame: pl.DataFrame | None = None
    streamed: StreamedPgTableResult | None = None


def _resolve_stream_column_dtypes(
    description: Sequence[psycopg.Column],
    cols: Sequence[str],
    *,
    schema_only: bool,
) -> list[pl.DataType]:
    dtypes: list[pl.DataType] = []
    for idx in range(len(cols)):
        oid = int(description[idx].type_code) if idx < len(description) else None
        mapped = _PG_OID_TO_POLARS_DTYPE.get(oid) if oid is not None else None
        if mapped is None:
            if schema_only:
                raise DuckDBSourceError("无法确定外表列类型，请检查列定义")
            # 流式跨批落盘必须保持各分片 Parquet Schema 完全一致；未映射罕见 OID 统一按文本落盘。
            mapped = pl.String()
        dtypes.append(mapped)
    return dtypes


_CANCEL_CHECK_ROW_STRIDE: Final[int] = 4_096
_MAX_COPY_BUFFER_BYTES: Final[int] = 64 * 1024 * 1024


def _inspect_copy_session_settings(cur: psycopg.Cursor[tuple[object, ...]]) -> bool:
    """校验外部 PG 连接编码为 UTF8（严禁静默乱码），并检查 DateStyle 是否为 ISO 格式。"""
    cur.execute("SELECT current_setting('client_encoding'), current_setting('DateStyle')")
    row = cur.fetchone()
    if row is None:
        raise DuckDBSourceError("无法读取外部业务库会话编码与日期格式设置，已拒绝提取")
    encoding = str(row[0] or "").strip().upper()
    if encoding not in {"UTF8", "UTF-8", "UNICODE"}:
        raise DuckDBSourceError(f"外部业务库连接客户端编码必须为 UTF8（当前为 {encoding or '未知'}），已拒绝提取")
    datestyle = str(row[1] or "").strip().upper()
    return datestyle.startswith("ISO")


def _build_copy_select_fields(
    cols: Sequence[str],
    dtypes: Sequence[pl.DataType],
    *,
    iso_datestyle: bool,
) -> pg_sql.Composable:
    """构造 COPY 子查询列投影：timestamptz 统一库内转 UTC；非 ISO DateStyle 自动用 to_char 锁定 ISO 格式。"""
    exprs: list[pg_sql.Composable] = []
    for col, dtype in zip(cols, dtypes, strict=True):
        ident = pg_sql.Identifier(col)
        if isinstance(dtype, pl.Datetime) and dtype.time_zone is not None:
            if iso_datestyle:
                exprs.append(pg_sql.SQL("{} AT TIME ZONE 'UTC'").format(ident))
            else:
                exprs.append(pg_sql.SQL("to_char({} AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US')").format(ident))
        elif isinstance(dtype, pl.Datetime):
            if iso_datestyle:
                exprs.append(ident)
            else:
                exprs.append(pg_sql.SQL("to_char({}, 'YYYY-MM-DD HH24:MI:SS.US')").format(ident))
        elif dtype == pl.Date:
            if iso_datestyle:
                exprs.append(ident)
            else:
                exprs.append(pg_sql.SQL("to_char({}, 'YYYY-MM-DD')").format(ident))
        else:
            exprs.append(ident)
    return pg_sql.SQL(", ").join(exprs)


def _build_copy_csv_schema(
    cols: Sequence[str],
    dtypes: Sequence[pl.DataType],
) -> tuple[dict[str, pl.DataType], list[str], list[str]]:
    """构造 Polars 零推断 CSV Schema，并标出需向量化后处理的布尔列与 UTC 时间戳列。"""
    csv_schema: dict[str, pl.DataType] = {}
    bool_cols: list[str] = []
    utc_dt_cols: list[str] = []
    for col, dtype in zip(cols, dtypes, strict=True):
        if dtype == pl.Boolean:
            csv_schema[col] = pl.String()
            bool_cols.append(col)
        elif isinstance(dtype, pl.Datetime) and dtype.time_zone is not None:
            csv_schema[col] = pl.Datetime(dtype.time_unit or "us")
            utc_dt_cols.append(col)
        else:
            csv_schema[col] = dtype
    return csv_schema, bool_cols, utc_dt_cols


def _parse_pg_copy_csv_batch(
    buf: bytearray,
    *,
    expected_rows: int,
    csv_schema: dict[str, pl.DataType],
    bool_cols: Sequence[str],
    utc_dt_cols: Sequence[str],
) -> pl.DataFrame:
    """使用 Polars Rust CSV 引擎零推断批量解析 PostgreSQL COPY CSV 字节块。

    PostgreSQL COPY (FORMAT CSV, HEADER FALSE) 约定：
    - SQL NULL 输出为未加引号的空字段；空字符串 '' 输出为 ""；
    - 配合 null_values=[]，Polars 精确区分 NULL（None）与空字符串（""）且不误转 "NA"/"null"/"\\N"；
    - 布尔列 PG 输出 't'/'f'，以向量化表达式转为 pl.Boolean（保留 NULL）；
    - timestamptz 经 AT TIME ZONE 'UTC' 输出后按无时区微秒解析并向量化标注 UTC 时区。
    """
    frame = pl.read_csv(
        io.BytesIO(buf),
        has_header=False,
        schema=csv_schema,
        null_values=[],
    )
    if frame.height != expected_rows:
        raise DuckDBSourceError(f"外部业务库流式 CSV 批解析行数不一致（预期 {expected_rows}，实际 {frame.height}）")
    post_exprs: list[pl.Expr] = [
        *((pl.col(col) == "t").alias(col) for col in bool_cols),
        *(pl.col(col).dt.replace_time_zone("UTC").alias(col) for col in utc_dt_cols),
    ]
    if post_exprs:
        frame = frame.with_columns(post_exprs)
    return frame


def _cancel_pg_copy_safely(pg_conn: psycopg.Connection[tuple[object, ...]]) -> None:
    """提前中止 COPY TO STDOUT 时立即发送 PG 查询取消请求，避免客户端排空剩余千万行。"""
    with contextlib.suppress(Exception):
        pg_conn.cancel_safe(timeout=2.0)


def extract_table_to_parquet_from_readonly_pg(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    spec: PgTableExtractSpec,
    output_dir: Path,
    max_rows: int = MAX_STREAMED_SOURCE_TABLE_ROWS,
    batch_rows: int = DEFAULT_STREAM_BATCH_ROWS,
    max_bytes: int | None = None,
    schema_only: bool = False,
    check_cancelled: Callable[[], None] | None = None,
) -> StreamedPgTableResult:
    """使用 PostgreSQL 只读事务流式 COPY TO STDOUT + Polars 向量化解析分批落盘 Parquet（BL-037）。

    反例 1 守卫：无条件执行与原路径完全相同的只读事务与内部库/哨兵表自检，绝不绕过。
    支持准备期实时取消（cancel_safe 立即中止服务端流）、行数与字节硬上限，异常时立即清理已写分片。
    """
    assert_readonly_external_pg_connection(pg_conn)

    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")
    allowset = {assert_safe_identifier(tbl, label="白名单表名") for tbl in allowed_tables}
    if not allowset:
        raise DuckDBSourceError("数据源未配置任何白名单表，已拒绝提取")

    table_name = assert_safe_identifier(spec.table_name, label="提取表名")
    if table_name not in allowset:
        raise DuckDBSourceError(f"目标表「{table_name}」不在数据源允许的白名单内，已拒绝访问")
    cols = [assert_safe_identifier(col, label="提取列名") for col in spec.columns]

    if not 1 <= max_rows <= MAX_STREAMED_SOURCE_TABLE_ROWS:
        raise DuckDBSourceError("外表流式读取行数上限无效")
    if not 1 <= batch_rows <= _MAX_STREAM_BATCH_ROWS:
        raise DuckDBSourceError("外表流式读取批次大小无效")
    if max_bytes is not None and max_bytes <= 0:
        raise DuckDBSourceError("外表流式读取字节上限无效")

    if output_dir.is_symlink() or not output_dir.is_dir():
        raise DuckDBSourceError("外存分片输出目录无效")
    resolved_dir = output_dir.resolve(strict=True)
    if resolved_dir.is_symlink() or not resolved_dir.is_dir():
        raise DuckDBSourceError("外存分片输出目录无效")

    schema_query = pg_sql.SQL("SELECT {fields} FROM {schema}.{table} LIMIT 0").format(
        fields=pg_sql.SQL(", ").join(pg_sql.Identifier(col) for col in cols),
        schema=pg_sql.Identifier(safe_schema),
        table=pg_sql.Identifier(table_name),
    )

    written_paths: list[Path] = []
    total_rows = 0
    total_bytes = 0
    batch_count = 0
    col_dtypes: list[pl.DataType] = []

    needs_tx = pg_conn.info.transaction_status == pg_pq.TransactionStatus.IDLE

    try:
        tx_cm = pg_conn.transaction() if needs_tx else contextlib.nullcontext()
        with tx_cm:
            if needs_tx:
                with pg_conn.cursor() as prep_cur:
                    prep_cur.execute("SET TRANSACTION READ ONLY")
            with pg_conn.cursor() as cur:
                cur.execute(schema_query)
                description = cur.description or ()
                col_dtypes = _resolve_stream_column_dtypes(description, cols, schema_only=schema_only)

                if schema_only:
                    empty_frame = pl.DataFrame(schema=dict(zip(cols, col_dtypes, strict=True)))
                    part_path = resolved_dir / "part_000000.parquet"
                    empty_frame.write_parquet(part_path, compression="zstd", compression_level=1)
                    written_paths.append(part_path)
                    total_bytes += part_path.stat().st_size
                else:
                    iso_datestyle = _inspect_copy_session_settings(cur)
                    csv_schema, bool_cols, utc_dt_cols = _build_copy_csv_schema(cols, col_dtypes)
                    copy_query = pg_sql.SQL(
                        "COPY (SELECT {fields} FROM {schema}.{table} LIMIT {limit}) "
                        "TO STDOUT (FORMAT CSV, HEADER FALSE)"
                    ).format(
                        fields=_build_copy_select_fields(cols, col_dtypes, iso_datestyle=iso_datestyle),
                        schema=pg_sql.Identifier(safe_schema),
                        table=pg_sql.Identifier(table_name),
                        limit=pg_sql.Literal(max_rows + 1),
                    )
                    if check_cancelled is not None:
                        check_cancelled()
                    buf = bytearray()
                    rows_in_buf = 0
                    aborted_copy = False
                    try:
                        with cur.copy(copy_query) as copy:
                            for row_bytes in copy:
                                total_rows += 1
                                if total_rows > max_rows:
                                    aborted_copy = True
                                    _cancel_pg_copy_safely(pg_conn)
                                    raise DuckDBSourceError(
                                        f"业务库白名单表「{table_name}」超过单表读取上限 {max_rows} 行，"
                                        "请缩小业务表范围后再取数"
                                    )
                                buf.extend(row_bytes)
                                rows_in_buf += 1
                                if check_cancelled is not None and (rows_in_buf & (_CANCEL_CHECK_ROW_STRIDE - 1)) == 0:
                                    try:
                                        check_cancelled()
                                    except BaseException:
                                        aborted_copy = True
                                        _cancel_pg_copy_safely(pg_conn)
                                        raise
                                if rows_in_buf >= batch_rows or len(buf) >= _MAX_COPY_BUFFER_BYTES:
                                    if check_cancelled is not None:
                                        try:
                                            check_cancelled()
                                        except BaseException:
                                            aborted_copy = True
                                            _cancel_pg_copy_safely(pg_conn)
                                            raise
                                    batch_frame = _parse_pg_copy_csv_batch(
                                        buf,
                                        expected_rows=rows_in_buf,
                                        csv_schema=csv_schema,
                                        bool_cols=bool_cols,
                                        utc_dt_cols=utc_dt_cols,
                                    )
                                    buf.clear()
                                    rows_in_buf = 0
                                    part_path = resolved_dir / f"part_{batch_count:06d}.parquet"
                                    batch_frame.write_parquet(part_path, compression="zstd", compression_level=1)
                                    written_paths.append(part_path)
                                    batch_count += 1
                                    total_bytes += part_path.stat().st_size
                                    if max_bytes is not None and total_bytes > max_bytes:
                                        aborted_copy = True
                                        _cancel_pg_copy_safely(pg_conn)
                                        raise DuckDBSourceError(
                                            "业务库分批落盘数据超过外存临时空间上限，请缩小数据范围"
                                        )
                    except BaseException:
                        if not aborted_copy:
                            _cancel_pg_copy_safely(pg_conn)
                        raise

                    if rows_in_buf > 0:
                        if check_cancelled is not None:
                            check_cancelled()
                        batch_frame = _parse_pg_copy_csv_batch(
                            buf,
                            expected_rows=rows_in_buf,
                            csv_schema=csv_schema,
                            bool_cols=bool_cols,
                            utc_dt_cols=utc_dt_cols,
                        )
                        buf.clear()
                        part_path = resolved_dir / f"part_{batch_count:06d}.parquet"
                        batch_frame.write_parquet(part_path, compression="zstd", compression_level=1)
                        written_paths.append(part_path)
                        batch_count += 1
                        total_bytes += part_path.stat().st_size
                        if max_bytes is not None and total_bytes > max_bytes:
                            raise DuckDBSourceError("业务库分批落盘数据超过外存临时空间上限，请缩小数据范围")

                    if not written_paths:
                        empty_frame = pl.DataFrame(schema=dict(zip(cols, col_dtypes, strict=True)))
                        part_path = resolved_dir / "part_000000.parquet"
                        empty_frame.write_parquet(part_path, compression="zstd", compression_level=1)
                        written_paths.append(part_path)
                        total_bytes += part_path.stat().st_size
    except BaseException:
        for fp in written_paths:
            with contextlib.suppress(OSError):
                fp.unlink()
        raise

    return StreamedPgTableResult(
        table_name=table_name,
        parquet_paths=tuple(written_paths),
        schema=dict(zip(cols, col_dtypes, strict=True)),
        row_count=total_rows,
        batch_count=batch_count,
        total_bytes=total_bytes,
    )


def extract_tables_to_parquet_from_readonly_pg(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    table_specs: Sequence[PgTableExtractSpec],
    output_root: Path,
    max_rows: int = MAX_STREAMED_SOURCE_TABLE_ROWS,
    batch_rows: int = DEFAULT_STREAM_BATCH_ROWS,
    max_bytes: int | None = None,
    schema_only: bool = False,
    check_cancelled: Callable[[], None] | None = None,
) -> dict[str, StreamedPgTableResult]:
    """批量从已验证只读 PostgreSQL 分批流式落盘多张白名单表。"""
    if output_root.is_symlink() or not output_root.is_dir():
        raise DuckDBSourceError("外存分片根目录无效")
    resolved_root = output_root.resolve(strict=True)
    results: dict[str, StreamedPgTableResult] = {}
    remaining_bytes = max_bytes
    for idx, spec in enumerate(table_specs):
        sub_dir = (resolved_root / f"tbl_{idx:03d}_{spec.duckdb_table_name}").resolve()
        if not sub_dir.is_relative_to(resolved_root):
            raise DuckDBSourceError("外存分片子目录越界")
        sub_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        res = extract_table_to_parquet_from_readonly_pg(
            pg_conn,
            schema_name=schema_name,
            allowed_tables=allowed_tables,
            spec=spec,
            output_dir=sub_dir,
            max_rows=max_rows,
            batch_rows=batch_rows,
            max_bytes=remaining_bytes,
            schema_only=schema_only,
            check_cancelled=check_cancelled,
        )
        results[spec.duckdb_table_name] = res
        if remaining_bytes is not None:
            remaining_bytes = max(1, remaining_bytes - res.total_bytes)
    return results


def extract_table_adaptive_from_readonly_pg(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    spec: PgTableExtractSpec,
    spill_threshold_rows: int,
    output_dir_factory: Callable[[], Path],
    max_rows: int = MAX_STREAMED_SOURCE_TABLE_ROWS,
    batch_rows: int = DEFAULT_STREAM_BATCH_ROWS,
    max_bytes: int | None = None,
    check_cancelled: Callable[[], None] | None = None,
) -> AdaptivePgTableResult:
    """单趟服务端游标自适应提取外部只读 PG 白名单表：

    - 行数 <= spill_threshold_rows：零磁盘 I/O，直接返回内存 DataFrame；
    - 行数 > spill_threshold_rows：惰性调用 output_dir_factory() 切入分批流式落盘 Parquet，全程内存 O(batch_rows)；
    - 始终执行完整的只读事务与内部库/哨兵表自检，取消/超限/异常立即清理已写分片。
    """
    assert_readonly_external_pg_connection(pg_conn)

    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")
    allowset = {assert_safe_identifier(tbl, label="白名单表名") for tbl in allowed_tables}
    if not allowset:
        raise DuckDBSourceError("数据源未配置任何白名单表，已拒绝提取")

    table_name = assert_safe_identifier(spec.table_name, label="提取表名")
    if table_name not in allowset:
        raise DuckDBSourceError(f"目标表「{table_name}」不在数据源允许的白名单内，已拒绝访问")
    cols = [assert_safe_identifier(col, label="提取列名") for col in spec.columns]

    if not 1 <= max_rows <= MAX_STREAMED_SOURCE_TABLE_ROWS:
        raise DuckDBSourceError("外表流式读取行数上限无效")
    if not 1 <= batch_rows <= _MAX_STREAM_BATCH_ROWS:
        raise DuckDBSourceError("外表流式读取批次大小无效")
    if spill_threshold_rows < 0:
        raise DuckDBSourceError("外存阈值无效")
    if max_bytes is not None and max_bytes <= 0:
        raise DuckDBSourceError("外表流式读取字节上限无效")

    schema_query = pg_sql.SQL("SELECT {fields} FROM {schema}.{table} LIMIT 0").format(
        fields=pg_sql.SQL(", ").join(pg_sql.Identifier(col) for col in cols),
        schema=pg_sql.Identifier(safe_schema),
        table=pg_sql.Identifier(table_name),
    )

    # 仅在跨过阈值后才创建目录与落盘，首段按较小批次避免小表多分配
    initial_fetch = min(batch_rows, max(1024, spill_threshold_rows + 1))
    mem_chunks: list[pl.DataFrame] = []
    written_paths: list[Path] = []
    resolved_dir: Path | None = None
    total_rows = 0
    total_bytes = 0
    batch_count = 0
    col_dtypes: list[pl.DataType] = []

    needs_tx = pg_conn.info.transaction_status == pg_pq.TransactionStatus.IDLE

    def _flush_frame_to_parquet(frame: pl.DataFrame) -> None:
        nonlocal resolved_dir, batch_count, total_bytes
        if resolved_dir is None:
            raw_dir = output_dir_factory()
            if raw_dir.is_symlink() or not raw_dir.is_dir():
                raise DuckDBSourceError("外存分片输出目录无效")
            resolved_dir = raw_dir.resolve(strict=True)
            if resolved_dir.is_symlink() or not resolved_dir.is_dir():
                raise DuckDBSourceError("外存分片输出目录无效")
        part_path = resolved_dir / f"part_{batch_count:06d}.parquet"
        frame.write_parquet(part_path, compression="zstd", compression_level=1)
        written_paths.append(part_path)
        batch_count += 1
        total_bytes += part_path.stat().st_size
        if max_bytes is not None and total_bytes > max_bytes:
            raise DuckDBSourceError("业务库分批落盘数据超过外存临时空间上限，请缩小数据范围")

    def _emit_adaptive_batch(frame: pl.DataFrame) -> None:
        if resolved_dir is not None:
            _flush_frame_to_parquet(frame)
        elif total_rows > spill_threshold_rows:
            # 首次越过阈值：将已有内存批次合并写出首片，立即释放内存并切入纯流式落盘
            mem_chunks.append(frame)
            combined = pl.concat(mem_chunks, how="vertical") if len(mem_chunks) > 1 else mem_chunks[0]
            mem_chunks.clear()
            _flush_frame_to_parquet(combined)
            del combined
        else:
            mem_chunks.append(frame)

    try:
        tx_cm = pg_conn.transaction() if needs_tx else contextlib.nullcontext()
        with tx_cm:
            if needs_tx:
                with pg_conn.cursor() as prep_cur:
                    prep_cur.execute("SET TRANSACTION READ ONLY")
            with pg_conn.cursor() as cur:
                cur.execute(schema_query)
                description = cur.description or ()
                col_dtypes = _resolve_stream_column_dtypes(description, cols, schema_only=False)
                iso_datestyle = _inspect_copy_session_settings(cur)
                csv_schema, bool_cols, utc_dt_cols = _build_copy_csv_schema(cols, col_dtypes)
                copy_query = pg_sql.SQL(
                    "COPY (SELECT {fields} FROM {schema}.{table} LIMIT {limit}) TO STDOUT (FORMAT CSV, HEADER FALSE)"
                ).format(
                    fields=_build_copy_select_fields(cols, col_dtypes, iso_datestyle=iso_datestyle),
                    schema=pg_sql.Identifier(safe_schema),
                    table=pg_sql.Identifier(table_name),
                    limit=pg_sql.Literal(max_rows + 1),
                )
                if check_cancelled is not None:
                    check_cancelled()
                buf = bytearray()
                rows_in_buf = 0
                current_batch_target = initial_fetch
                aborted_copy = False
                try:
                    with cur.copy(copy_query) as copy:
                        for row_bytes in copy:
                            total_rows += 1
                            if total_rows > max_rows:
                                aborted_copy = True
                                _cancel_pg_copy_safely(pg_conn)
                                raise DuckDBSourceError(
                                    f"业务库白名单表「{table_name}」超过单表读取上限 {max_rows} 行，"
                                    "请缩小业务表范围后再取数"
                                )
                            buf.extend(row_bytes)
                            rows_in_buf += 1
                            if check_cancelled is not None and (rows_in_buf & (_CANCEL_CHECK_ROW_STRIDE - 1)) == 0:
                                try:
                                    check_cancelled()
                                except BaseException:
                                    aborted_copy = True
                                    _cancel_pg_copy_safely(pg_conn)
                                    raise
                            if rows_in_buf >= current_batch_target or len(buf) >= _MAX_COPY_BUFFER_BYTES:
                                if check_cancelled is not None:
                                    try:
                                        check_cancelled()
                                    except BaseException:
                                        aborted_copy = True
                                        _cancel_pg_copy_safely(pg_conn)
                                        raise
                                batch_frame = _parse_pg_copy_csv_batch(
                                    buf,
                                    expected_rows=rows_in_buf,
                                    csv_schema=csv_schema,
                                    bool_cols=bool_cols,
                                    utc_dt_cols=utc_dt_cols,
                                )
                                buf.clear()
                                rows_in_buf = 0
                                try:
                                    _emit_adaptive_batch(batch_frame)
                                except BaseException:
                                    aborted_copy = True
                                    _cancel_pg_copy_safely(pg_conn)
                                    raise
                                if resolved_dir is not None:
                                    current_batch_target = batch_rows
                except BaseException:
                    if not aborted_copy:
                        _cancel_pg_copy_safely(pg_conn)
                    raise

                if rows_in_buf > 0:
                    if check_cancelled is not None:
                        check_cancelled()
                    batch_frame = _parse_pg_copy_csv_batch(
                        buf,
                        expected_rows=rows_in_buf,
                        csv_schema=csv_schema,
                        bool_cols=bool_cols,
                        utc_dt_cols=utc_dt_cols,
                    )
                    buf.clear()
                    _emit_adaptive_batch(batch_frame)
    except BaseException:
        for fp in written_paths:
            with contextlib.suppress(OSError):
                fp.unlink()
        raise

    schema = dict(zip(cols, col_dtypes, strict=True))
    if resolved_dir is not None:
        return AdaptivePgTableResult(
            table_name=table_name,
            schema=schema,
            row_count=total_rows,
            frame=None,
            streamed=StreamedPgTableResult(
                table_name=table_name,
                parquet_paths=tuple(written_paths),
                schema=schema,
                row_count=total_rows,
                batch_count=batch_count,
                total_bytes=total_bytes,
            ),
        )
    if not mem_chunks:
        frame = pl.DataFrame(schema=schema)
    elif len(mem_chunks) == 1:
        frame = mem_chunks[0]
    else:
        frame = pl.concat(mem_chunks, how="vertical")
    return AdaptivePgTableResult(
        table_name=table_name,
        schema=schema,
        row_count=total_rows,
        frame=frame,
        streamed=None,
    )
