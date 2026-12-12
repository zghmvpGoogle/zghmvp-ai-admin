"""零外网沙箱 DuckDB 聚合与只读 PostgreSQL 白名单表提取模块。

安全不变量：
1. DuckDB 内存连接强制开启 enable_external_access=False，禁止 SQL 读取宿主机文件或在线下载扩展；
2. 仅允许执行单条只读 SELECT / WITH 查询语句，采用单遍词法扫描防止注释/引号错位绕过；
3. 从外部只读 PostgreSQL 提取前执行纯 SQL 只读与反内部库自检，仅允许查询位于 allowed_tables 白名单
   且通过标识符正则校验的表与列，并按 PostgreSQL OID 显式构造 Polars 列类型。
"""

from __future__ import annotations

import math
import re
import threading
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Final
from uuid import UUID

import duckdb
import polars as pl
import psycopg
from psycopg import errors as psycopg_errors
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.engine.analytics.arrow import ArrowStreamAdapter
from app.engine.analytics.readonly_pg import (
    IDENTIFIER_RE,
    DuckDBQueryTimeoutError,
    DuckDBSourceError,
    PgTableExtractSpec,
    assert_readonly_external_pg_connection,
    assert_safe_identifier,
    extract_tables_from_readonly_pg,
)
from app.engine.formulas.models import EFFECTIVE_MONTH_PATTERN

FETCH_MONTH_PARAM_NAME: Final[str] = "effective_month"
FETCH_MONTH_PLACEHOLDER: Final[str] = f"${FETCH_MONTH_PARAM_NAME}"
MAX_FETCH_SQL_LENGTH: Final[int] = 20_000
MAX_FETCH_PREVIEW_LIMIT: Final[int] = 200
_EFFECTIVE_MONTH_RE: Final[re.Pattern[str]] = re.compile(EFFECTIVE_MONTH_PATTERN)
_DOLLAR_QUOTE_RE: Final[re.Pattern[str]] = re.compile(r"\$[A-Za-z_0-9]*\$")
_NAMED_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)\b")
_POSITIONAL_PARAM_RE: Final[re.Pattern[str]] = re.compile(r"\$([0-9]+)\b")
_READONLY_START_RE: Final[re.Pattern[str]] = re.compile(r"^(?:select|with)\b")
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


class FetchPreviewColumn(BaseModel):
    """取数预览结果单列元数据。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="列名")
    data_type: str = Field(description="逻辑数据类型描述")


class FetchPreviewExecutionResult(BaseModel):
    """取数预览执行结果（包含列清单、截断后样例行与耗时）。"""

    model_config = ConfigDict(extra="forbid")

    columns: list[FetchPreviewColumn] = Field(description="返回列清单（保持 SQL 输出顺序）")
    rows: list[dict[str, JsonValue]] = Field(description="前若干行预览记录")
    returned_row_count: int = Field(ge=0, description="本次返回的行数")
    limit: int = Field(ge=1, description="本次生效的行数上限")
    truncated: bool = Field(description="结果集是否因超过行数上限而被截断")
    elapsed_ms: int = Field(ge=0, description="取数查询耗时（毫秒）")


def _strip_sql_literals_and_comments(raw_sql: str) -> str:
    """单遍从左到右词法扫描 SQL，同步剥离字符串/标识符字面量与注释，阻断引号-注释错位绕过。"""
    out: list[str] = []
    idx = 0
    length = len(raw_sql)

    while idx < length:
        ch = raw_sql[idx]

        # 1) 单引号字符串字面量（支持 '' 转义）
        if ch == "'":
            idx += 1
            closed = False
            while idx < length:
                if raw_sql[idx] == "'":
                    if idx + 1 < length and raw_sql[idx + 1] == "'":
                        idx += 2
                        continue
                    idx += 1
                    closed = True
                    break
                idx += 1
            if not closed:
                raise DuckDBSourceError("聚合 SQL 包含未闭合的单引号字符串")
            out.append("''")
            continue

        # 2) 双引号标识符（支持 "" 转义）
        if ch == '"':
            idx += 1
            closed = False
            while idx < length:
                if raw_sql[idx] == '"':
                    if idx + 1 < length and raw_sql[idx + 1] == '"':
                        idx += 2
                        continue
                    idx += 1
                    closed = True
                    break
                idx += 1
            if not closed:
                raise DuckDBSourceError("聚合 SQL 包含未闭合的双引号标识符")
            out.append('""')
            continue

        # 3) 行注释 --...\n
        if ch == "-" and idx + 1 < length and raw_sql[idx + 1] == "-":
            idx += 2
            while idx < length and raw_sql[idx] != "\n":
                idx += 1
            out.append(" ")
            continue

        # 4) 块注释 /* ... */（支持嵌套计数，未闭合直接拒绝）
        if ch == "/" and idx + 1 < length and raw_sql[idx + 1] == "*":
            depth = 1
            idx += 2
            while idx < length and depth > 0:
                if raw_sql[idx] == "/" and idx + 1 < length and raw_sql[idx + 1] == "*":
                    depth += 1
                    idx += 2
                elif raw_sql[idx] == "*" and idx + 1 < length and raw_sql[idx + 1] == "/":
                    depth -= 1
                    idx += 2
                else:
                    idx += 1
            if depth != 0:
                raise DuckDBSourceError("聚合 SQL 包含未闭合的块注释")
            out.append(" ")
            continue

        # 5) 禁止美元引号字面量（$$ / $tag$）；允许 DuckDB 命名参数 $effective_month
        if ch == "$":
            dq_match = _DOLLAR_QUOTE_RE.match(raw_sql, idx)
            if dq_match is not None:
                raise DuckDBSourceError("聚合 SQL 禁止使用美元引号（$$ / $tag$）字面量")

        out.append(ch)
        idx += 1

    return "".join(out)


def _validate_readonly_aggregation_sql(raw_sql: str) -> tuple[str, str]:
    """校验聚合 SQL 仅为单条只读 SELECT / WITH 查询，返回（待执行 SQL，词法清洗后 SQL）。"""
    cleaned = raw_sql.strip()
    if not cleaned:
        raise DuckDBSourceError("聚合 SQL 不能为空")

    lexed = _strip_sql_literals_and_comments(cleaned).strip()
    normalized_tail = lexed.rstrip(";").strip()
    if not normalized_tail:
        raise DuckDBSourceError("聚合 SQL 不能为空")
    if ";" in normalized_tail:
        raise DuckDBSourceError("聚合 SQL 仅允许单条查询语句，禁止包含分号分隔的多语句")

    lowered = normalized_tail.lower()
    if _READONLY_START_RE.match(lowered) is None:
        raise DuckDBSourceError("聚合 SQL 必须以 SELECT 或 WITH 开头（仅允许只读查询）")

    match = _FORBIDDEN_SQL_RE.search(normalized_tail)
    if match is not None:
        raise DuckDBSourceError(f"聚合 SQL 包含禁止的非只读或外部访问关键字：{match.group(0).upper()}")

    return cleaned.rstrip(";").strip(), normalized_tail


def validate_readonly_fetch_sql(raw_sql: str) -> tuple[str, str]:
    """校验方案只读取数 SQL：复用只读单语句校验，并限制命名参数仅允许 $effective_month。"""
    if not isinstance(raw_sql, str) or "\x00" in raw_sql:
        raise DuckDBSourceError("取数 SQL 不能包含非法空字符")
    if len(raw_sql.strip()) > MAX_FETCH_SQL_LENGTH:
        raise DuckDBSourceError(f"取数 SQL 长度不能超过 {MAX_FETCH_SQL_LENGTH} 个字符")

    safe_sql, lexed_sql = _validate_readonly_aggregation_sql(raw_sql)

    if _POSITIONAL_PARAM_RE.search(lexed_sql) is not None:
        raise DuckDBSourceError(
            f"取数 SQL 不支持位置参数，请使用命名月份参数 {FETCH_MONTH_PLACEHOLDER}（格式 YYYY-MM）"
        )

    unknown_params = sorted(
        {f"${name}" for name in _NAMED_PARAM_RE.findall(lexed_sql) if name != FETCH_MONTH_PARAM_NAME}
    )
    if unknown_params:
        joined = "、".join(unknown_params)
        raise DuckDBSourceError(
            f"取数 SQL 包含未支持的命名参数（{joined}），仅支持月份参数 {FETCH_MONTH_PLACEHOLDER}（格式 YYYY-MM）"
        )

    return safe_sql, lexed_sql


@contextmanager
def open_sandboxed_duckdb() -> Generator[duckdb.DuckDBPyConnection]:
    """打开内存态、禁外部访问的沙箱 DuckDB 连接（零宿主机文件访问、零联网扩展加载）。"""
    con = duckdb.connect(":memory:", config={"enable_external_access": False})
    try:
        yield con
    finally:
        con.close()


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
    safe_sql, lexed_sql = _validate_readonly_aggregation_sql(aggregation_sql)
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
            safe_view = assert_safe_identifier(view_name, label="注册视图名")
            registered_frames[safe_view] = frame

    all_params: dict[str, object] = {"effective_month": effective_month}
    if extra_params is not None:
        all_params.update(extra_params)
    used_params = {k: v for k, v in all_params.items() if re.search(rf"\${re.escape(k)}\b", lexed_sql)}

    try:
        with open_sandboxed_duckdb() as con:
            for view_name, frame in registered_frames.items():
                con.register(view_name, ArrowStreamAdapter(frame))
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


def _to_json_value(value: object) -> JsonValue:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        numeric = float(value)
        return numeric if math.isfinite(numeric) else None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, list):
        return [_to_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _to_json_value(v) for k, v in value.items()}
    return str(value)


def _discover_referenced_pg_table_specs(
    pg_conn: psycopg.Connection[tuple[object, ...]],
    *,
    schema_name: str,
    allowed_tables: Sequence[str],
    lexed_sql: str,
) -> list[PgTableExtractSpec]:
    """根据 SQL 中引用的白名单表名，从只读 PG 的 information_schema.columns 探测其列清单。"""
    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")
    normalized_allowed = list(dict.fromkeys(assert_safe_identifier(t, label="白名单表名") for t in allowed_tables))
    if not normalized_allowed:
        raise DuckDBSourceError("所选业务数据源未配置白名单表，无法执行取数")

    referenced_tables = [
        tbl for tbl in normalized_allowed if re.search(rf"\b{re.escape(tbl)}\b", lexed_sql, re.IGNORECASE) is not None
    ]
    if not referenced_tables:
        return []

    with pg_conn.cursor() as cur:
        cur.execute(
            """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = %s
              AND table_name = ANY(%s)
            ORDER BY table_name ASC, ordinal_position ASC
            """,
            (safe_schema, referenced_tables),
        )
        cols_by_table: dict[str, list[str]] = {tbl: [] for tbl in referenced_tables}
        for tbl_name, col_name in cur.fetchall():
            tbl_key = str(tbl_name)
            col_key = str(col_name)
            if tbl_key in cols_by_table and IDENTIFIER_RE.fullmatch(col_key) is not None:
                cols_by_table[tbl_key].append(col_key)

    return [
        PgTableExtractSpec(table_name=tbl, columns=cols_by_table[tbl])
        for tbl in referenced_tables
        if cols_by_table[tbl]
    ]


def execute_readonly_fetch_preview(
    *,
    fetch_sql: str,
    effective_month: str,
    limit: int = 50,
    timeout_seconds: float = 10.0,
    tables: Mapping[str, pl.DataFrame] | None = None,
    pg_conn: psycopg.Connection[tuple[object, ...]] | None = None,
    schema_name: str = "public",
    allowed_tables: Sequence[str] = (),
) -> FetchPreviewExecutionResult:
    """在零外网沙箱 DuckDB 中按月份执行方案取数预览，强制行数上限与超时中断。"""
    if _EFFECTIVE_MONTH_RE.fullmatch(effective_month) is None:
        raise DuckDBSourceError("考核月份格式无效，须为 YYYY-MM（例如 2026-10）")
    if limit < 1 or limit > MAX_FETCH_PREVIEW_LIMIT:
        raise DuckDBSourceError(f"预览行数上限必须在 1 到 {MAX_FETCH_PREVIEW_LIMIT} 之间")
    if timeout_seconds <= 0:
        raise DuckDBSourceError("查询超时时间必须大于 0 秒")

    safe_sql, lexed_sql = validate_readonly_fetch_sql(fetch_sql)
    started = time.perf_counter()
    deadline = started + timeout_seconds
    registered_frames: dict[str, pl.DataFrame] = {}
    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")

    if pg_conn is not None:
        assert_readonly_external_pg_connection(pg_conn)
        try:
            specs = _discover_referenced_pg_table_specs(
                pg_conn,
                schema_name=safe_schema,
                allowed_tables=allowed_tables,
                lexed_sql=lexed_sql,
            )
            if specs:
                pg_frames = extract_tables_from_readonly_pg(
                    pg_conn,
                    schema_name=safe_schema,
                    allowed_tables=allowed_tables,
                    table_specs=specs,
                )
                registered_frames.update(pg_frames)
        except DuckDBSourceError:
            raise
        except psycopg_errors.QueryCanceled:
            raise DuckDBQueryTimeoutError(
                f"取数查询在业务库执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
            ) from None
        except psycopg.Error as exc:
            raise DuckDBSourceError(f"读取业务库白名单表失败：{exc}") from None

    if tables is not None:
        for view_name, frame in tables.items():
            safe_view = assert_safe_identifier(view_name, label="注册视图名")
            registered_frames[safe_view] = frame

    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise DuckDBQueryTimeoutError(f"取数查询执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围")

    used_params: dict[str, object] = (
        {FETCH_MONTH_PARAM_NAME: effective_month}
        if re.search(rf"\${re.escape(FETCH_MONTH_PARAM_NAME)}\b", lexed_sql) is not None
        else {}
    )

    try:
        with open_sandboxed_duckdb() as con:
            if safe_schema not in ("main", "temp") and registered_frames:
                con.execute(f'CREATE SCHEMA IF NOT EXISTS "{safe_schema}"')
            for view_name, frame in registered_frames.items():
                con.register(view_name, ArrowStreamAdapter(frame))
                if safe_schema not in ("main", "temp"):
                    con.execute(f'CREATE VIEW "{safe_schema}"."{view_name}" AS SELECT * FROM "{view_name}"')

            timer = threading.Timer(remaining, con.interrupt)
            timer.daemon = True
            timer.start()
            try:
                relation = con.sql(safe_sql, params=used_params) if used_params else con.sql(safe_sql)
                if relation is None:
                    raise DuckDBSourceError("取数 SQL 未返回查询结果集")
                limited_rel = relation.limit(limit + 1)
                df = pl.DataFrame(limited_rel)
            finally:
                timer.cancel()
    except DuckDBSourceError:
        raise
    except duckdb.InterruptException:
        raise DuckDBQueryTimeoutError(
            f"取数查询执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
        ) from None
    except duckdb.PermissionException as exc:
        raise DuckDBSourceError(f"沙箱安全策略拦截了外部访问操作：{exc}") from None
    except duckdb.CatalogException as exc:
        if pg_conn is not None:
            raise DuckDBSourceError(f"取数 SQL 引用的表或列不存在，或目标表未在数据源白名单中：{exc}") from None
        raise DuckDBSourceError(f"取数 SQL 引用的表或列不存在：{exc}") from None
    except duckdb.Error as exc:
        raise DuckDBSourceError(f"取数 SQL 执行失败：{exc}") from None

    truncated = df.height > limit
    preview_df = df.head(limit)
    elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
    columns = [FetchPreviewColumn(name=col, data_type=str(dtype)) for col, dtype in preview_df.schema.items()]
    rows = [{k: _to_json_value(v) for k, v in row.items()} for row in preview_df.to_dicts()]
    return FetchPreviewExecutionResult(
        columns=columns,
        rows=rows,
        returned_row_count=len(rows),
        limit=limit,
        truncated=truncated,
        elapsed_ms=elapsed_ms,
    )


def execute_readonly_fetch_full(
    *,
    fetch_sql: str,
    effective_month: str,
    timeout_seconds: float = 120.0,
    tables: Mapping[str, pl.DataFrame] | None = None,
    pg_conn: psycopg.Connection[tuple[object, ...]] | None = None,
    schema_name: str = "public",
    allowed_tables: Sequence[str] = (),
) -> pl.DataFrame:
    """在零外网沙箱 DuckDB 中按月份全量执行方案只读取数 SQL（无预览截断，供月度正式计算写输入快照）。"""
    if _EFFECTIVE_MONTH_RE.fullmatch(effective_month) is None:
        raise DuckDBSourceError("考核月份格式无效，须为 YYYY-MM（例如 2026-10）")
    if timeout_seconds <= 0:
        raise DuckDBSourceError("查询超时时间必须大于 0 秒")

    safe_sql, lexed_sql = validate_readonly_fetch_sql(fetch_sql)
    started = time.perf_counter()
    deadline = started + timeout_seconds
    registered_frames: dict[str, pl.DataFrame] = {}
    safe_schema = assert_safe_identifier(schema_name, label="Schema 名称")

    if pg_conn is not None:
        assert_readonly_external_pg_connection(pg_conn)
        try:
            specs = _discover_referenced_pg_table_specs(
                pg_conn,
                schema_name=safe_schema,
                allowed_tables=allowed_tables,
                lexed_sql=lexed_sql,
            )
            if specs:
                pg_frames = extract_tables_from_readonly_pg(
                    pg_conn,
                    schema_name=safe_schema,
                    allowed_tables=allowed_tables,
                    table_specs=specs,
                )
                registered_frames.update(pg_frames)
        except DuckDBSourceError:
            raise
        except psycopg_errors.QueryCanceled:
            raise DuckDBQueryTimeoutError(
                f"取数查询在业务库执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
            ) from None
        except psycopg.Error as exc:
            raise DuckDBSourceError(f"读取业务库白名单表失败：{exc}") from None

    if tables is not None:
        for view_name, frame in tables.items():
            safe_view = assert_safe_identifier(view_name, label="注册视图名")
            registered_frames[safe_view] = frame

    remaining = deadline - time.perf_counter()
    if remaining <= 0:
        raise DuckDBQueryTimeoutError(f"取数查询执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围")

    used_params: dict[str, object] = (
        {FETCH_MONTH_PARAM_NAME: effective_month}
        if re.search(rf"\${re.escape(FETCH_MONTH_PARAM_NAME)}\b", lexed_sql) is not None
        else {}
    )

    try:
        with open_sandboxed_duckdb() as con:
            if safe_schema not in ("main", "temp") and registered_frames:
                con.execute(f'CREATE SCHEMA IF NOT EXISTS "{safe_schema}"')
            for view_name, frame in registered_frames.items():
                con.register(view_name, ArrowStreamAdapter(frame))
                if safe_schema not in ("main", "temp"):
                    con.execute(f'CREATE VIEW "{safe_schema}"."{view_name}" AS SELECT * FROM "{view_name}"')

            timer = threading.Timer(remaining, con.interrupt)
            timer.daemon = True
            timer.start()
            try:
                relation = con.sql(safe_sql, params=used_params) if used_params else con.sql(safe_sql)
                if relation is None:
                    raise DuckDBSourceError("取数 SQL 未返回查询结果集")
                return pl.DataFrame(relation)
            finally:
                timer.cancel()
    except DuckDBSourceError:
        raise
    except duckdb.InterruptException:
        raise DuckDBQueryTimeoutError(
            f"取数查询执行超时（超过 {timeout_seconds:g} 秒），请优化 SQL 或缩小数据范围"
        ) from None
    except duckdb.PermissionException as exc:
        raise DuckDBSourceError(f"沙箱安全策略拦截了外部访问操作：{exc}") from None
    except duckdb.CatalogException as exc:
        if pg_conn is not None:
            raise DuckDBSourceError(f"取数 SQL 引用的表或列不存在，或目标表未在数据源白名单中：{exc}") from None
        raise DuckDBSourceError(f"取数 SQL 引用的表或列不存在：{exc}") from None
    except duckdb.Error as exc:
        raise DuckDBSourceError(f"取数 SQL 执行失败：{exc}") from None
