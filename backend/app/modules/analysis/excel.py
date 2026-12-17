"""纯自由本地表格预检与短期密封凭据：无文件存储、无跨请求缓存、不注册 AI 工具。"""

import asyncio
import base64
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID, uuid4

import polars as pl
from openpyxl.utils import get_column_letter
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.guard import UtcClock, read_clock
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.engine.analytics.excel import ERROR_MESSAGES, SHEET_ROW, Layout, Selection, sanitize_field_name
from app.engine.analytics.isolation import IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.nodes import LOCAL_EXCEL_DEPARTMENT
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits
from app.modules.analysis.runs import RunTracker
from app.modules.analysis.schemas import (
    Classification,
    ExcelGridRow,
    ExcelInspection,
    ExcelMergedSpan,
    ExcelPreview,
    ExcelSelectedColumn,
    ExcelSuggestedColumn,
)


def schema_digest(fields: dict[str, Classification]) -> str:
    """对节点列结构生成确定性摘要，防止凭据被重放到列定义不同的节点。"""
    canonical = json.dumps(sorted(fields.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class Binding:
    run: UUID
    node: str
    digest: str

    def aad(self, ctx: TenantContext) -> bytes:
        return (
            f"analysis.excel.v3/{ctx.tenant_id}/{ctx.require_human_account_id()}/{ctx.employee_id}/"
            f"{ctx.session_id}/{ctx.session_version}/{self.run}/{self.node}/{self.digest}"
        ).encode()


def structure(fields: dict[str, Classification]) -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            **{k: pl.Float64 if v == "measure" else pl.String for k, v in fields.items()},
            ROW_DEPARTMENT: pl.String,
        }
    )


def _row_hint(numbers: pl.Series) -> str:
    rows = "、".join(map(str, numbers.head(8).to_list()))
    return f"第 {rows} 行" + (f"等 {len(numbers)} 行" if len(numbers) > 8 else "")


def _parse(job: Job, payload: ExcelInspection) -> tuple[Layout, pl.DataFrame]:
    include_grid = not bool(payload.selected_columns)
    try:
        raw = base64.b64decode(payload.xlsx, validate=True)
        selection = Selection(
            sheet=payload.sheet,
            header=payload.header,
            header_end=payload.header_end,
            header_separator=payload.header_separator,
            data_start=payload.data_start,
            skip_tail_rows=payload.skip_tail_rows,
            fill_merged_cells=payload.fill_merged_cells,
            ignore_hidden=payload.ignore_hidden,
            formula_errors_as_null=payload.formula_errors_as_null,
            rows=min(10000, job.limits.source_max_rows),
            file_format=payload.file_format,
            include_grid=include_grid,
        )
        with job, job.process("excel") as pipe:
            pipe.send(selection.model_dump_json().encode())
            pipe.send(raw)
            status = pipe.receive()
            if status != b"ok":
                code = status.removeprefix(b"err:").decode("ascii", errors="ignore")
                message = ERROR_MESSAGES.get(code, ERROR_MESSAGES["corrupted_file"])  # type: ignore[arg-type]
                raise AppError(ErrorCode.VALIDATION_FAILED, message)
            layout = Layout.model_validate_json(pipe.receive())
            frame = pipe.read_frame(selection.rows) if payload.sheet else pl.DataFrame()
            return layout, frame
    except AppError:
        raise
    except IsolationError:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立工作簿解析隔离，请联系管理员检查运行环境") from None
    except LimitExceeded:
        raise AppError(
            ErrorCode.ANALYSIS_LIMIT,
            "表格超过解析上限（最多 2 MiB、10,000 行或 150,000 单元格），请缩小范围",
        ) from None
    except TimeoutError:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "表格解析超时") from None
    except ValueError, WorkerCrashed:
        raise AppError(ErrorCode.VALIDATION_FAILED, ERROR_MESSAGES["corrupted_file"]) from None


async def inspect(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    limits: Limits,
    payload: ExcelInspection,
    disconnected: Callable[[], Awaitable[bool]],
) -> tuple[Layout, pl.DataFrame]:
    # 与正式执行共用租户和账号并发名额。解析用独立作业号，不占用用户即将确认的运行号。
    job = Job(
        replace(limits, timeout_seconds=min(8, limits.timeout_seconds), memory_mb=min(128, limits.memory_mb), threads=1)
    )
    async with RunTracker(ctx, db, uuid4(), limits, None, candidate=True, platform=platform) as tracker:
        work = asyncio.create_task(tracker.supervise(job, lambda _: _parse(job, payload)))
        try:
            while not work.done():
                await asyncio.wait([work], timeout=0.1)
                if not work.done() and await disconnected():
                    raise AppError(ErrorCode.ANALYSIS_CANCELLED, "已取消工作簿解析")
            return work.result()
        finally:
            if not work.done():
                job.cancel()
                await asyncio.gather(work, return_exceptions=True)


def _parse_numeric_expr(column: str) -> pl.Expr:
    """兼容千分位逗号、常见货币符号（¥/￥/$）与百分比的纯 Polars 数值解析表达式。"""
    raw = pl.col(column).cast(pl.String).str.strip_chars()
    non_empty = pl.when(raw == "").then(None).otherwise(raw)
    no_comma = non_empty.str.replace_all(",", "")
    is_pct = no_comma.str.ends_with("%")
    stripped = (
        pl.when(is_pct)
        .then(no_comma.str.slice(0, no_comma.str.len_chars() - 1))
        .otherwise(no_comma)
        .str.strip_chars()
        .str.replace(r"^([+-]?)\s*[¥￥$]\s*", "${1}")
        .str.strip_chars()
    )
    numeric = stripped.cast(pl.Float64, strict=False)
    return pl.when(is_pct).then(numeric / 100.0).otherwise(numeric)


def _is_numeric_column(frame: pl.DataFrame, col_key: str) -> bool:
    if frame.is_empty() or col_key not in frame.columns:
        return False
    non_empty = frame.select(
        pl.col(col_key).cast(pl.String).str.strip_chars().alias("_raw"),
        _parse_numeric_expr(col_key).alias("_num"),
    ).filter(pl.col("_raw").is_not_null() & (pl.col("_raw") != ""))
    if non_empty.height == 0:
        return False
    invalid = non_empty.filter(pl.col("_num").is_null() | ~pl.col("_num").is_finite()).height
    return invalid == 0


def _build_suggestions(layout: Layout, columns: list[str], frame: pl.DataFrame) -> list[ExcelSuggestedColumn]:
    used: set[str] = set()
    suggestions: list[ExcelSuggestedColumn] = []
    for idx, header in enumerate(layout.headers, 1):
        letter = columns[idx - 1] if idx - 1 < len(columns) else get_column_letter(idx)
        name = sanitize_field_name(header or f"col_{idx}", used)
        is_num = _is_numeric_column(frame, str(idx))
        kind: Classification = "measure" if is_num else "dimension"
        data_type: Literal["数值", "文本"] = "数值" if is_num else "文本"
        suggestions.append(
            ExcelSuggestedColumn(
                index=idx,
                letter=letter,
                header=header,
                name=name,
                kind=kind,
                data_type=data_type,
            )
        )
    return suggestions


def normalize_selected_columns(
    layout: Layout,
    frame: pl.DataFrame,
    selected_columns: list[ExcelSelectedColumn],
) -> tuple[pl.DataFrame, dict[str, Literal["数值", "文本"]]]:
    """核对所选列序号/字段名，并以纯 Polars 向量化转换度量列与维度列（供临时预检与持久文件数据集共用）。"""
    if layout.header_warning:
        raise AppError(ErrorCode.VALIDATION_FAILED, layout.header_warning)
    if frame.is_empty():
        raise AppError(ErrorCode.VALIDATION_FAILED, ERROR_MESSAGES["empty_data"])

    indices = [col.index for col in selected_columns]
    names = [col.name for col in selected_columns]
    max_index = len(layout.headers)
    if (
        len(set(indices)) != len(indices)
        or len(set(names)) != len(names)
        or any(idx < 1 or idx > max_index for idx in indices)
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "所选列序号或输出字段名存在重复或越界，请检查列配置")

    fields: dict[str, Classification] = {col.name: col.kind for col in selected_columns}
    data = (
        frame.lazy()
        .select(
            pl.col(SHEET_ROW),
            *(pl.col(str(col.index)).alias(col.name) for col in selected_columns),
        )
        .collect()
    )

    normalized_cols: list[pl.Expr] = []
    detected_types: dict[str, Literal["数值", "文本"]] = {}
    for col in selected_columns:
        non_empty = data.select(
            pl.col(SHEET_ROW),
            pl.col(col.name).cast(pl.String).str.strip_chars().alias("_raw"),
            _parse_numeric_expr(col.name).alias("_num"),
        ).filter(pl.col("_raw").is_not_null() & (pl.col("_raw") != ""))
        invalid_rows = non_empty.filter(pl.col("_num").is_null() | ~pl.col("_num").is_finite())[SHEET_ROW]
        is_number = non_empty.height > 0 and len(invalid_rows) == 0
        if col.kind == "measure":
            if non_empty.height == 0:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"度量列「{col.name}」缺少有效数值，可改设为维度")
            if len(invalid_rows) > 0:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"度量列「{col.name}」{_row_hint(invalid_rows)}不是有效有限数值，请检查单元格或将其设为维度",
                )
            normalized_cols.append(_parse_numeric_expr(col.name).alias(col.name))
        else:
            normalized_cols.append(pl.col(col.name).cast(pl.String).alias(col.name))
        detected_types[col.name] = "数值" if is_number else "文本"

    schema = pl.Schema({k: pl.Float64 if v == "measure" else pl.String for k, v in fields.items()})
    clean = data.with_columns(normalized_cols).select(list(fields)).cast(schema)
    return clean, detected_types


def preview(
    ctx: TenantContext,
    payload: ExcelInspection,
    layout: Layout,
    frame: pl.DataFrame,
    box: SecretBox,
    clock: UtcClock,
) -> ExcelPreview:
    columns = layout.column_letters or [get_column_letter(i) for i in range(1, len(layout.headers) + 1)]
    is_structure_only = not payload.selected_columns
    suggestions = _build_suggestions(layout, columns, frame) if is_structure_only and layout.headers else []
    result = ExcelPreview(
        sheets=layout.sheets,
        columns=columns,
        headers=layout.headers,
        suggested_columns=suggestions,
        total_rows=layout.total_rows,
        detected_format=layout.detected_format,
        header_warning=layout.header_warning,
        grid=[ExcelGridRow(row_number=r.row_number, cells=r.cells) for r in layout.grid] if is_structure_only else [],
        merged_spans=(
            [
                ExcelMergedSpan(
                    start_row=s.start_row,
                    end_row=s.end_row,
                    start_col=s.start_col,
                    end_col=s.end_col,
                )
                for s in layout.merged_spans
            ]
            if is_structure_only
            else []
        ),
    )
    if is_structure_only:
        return result
    if payload.sheet is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请选择工作表")

    clean, detected_types = normalize_selected_columns(layout, frame, payload.selected_columns)
    result.types.update(detected_types)
    fields: dict[str, Classification] = {col.name: col.kind for col in payload.selected_columns}
    data = (
        clean.with_columns(pl.lit(LOCAL_EXCEL_DEPARTMENT).alias(ROW_DEPARTMENT))
        .select([*fields, ROW_DEPARTMENT])
        .cast(structure(fields).schema)
    )
    binding = Binding(payload.run_id, payload.node_id, schema_digest(fields))
    sealed = json.dumps(
        [int(read_clock(clock).timestamp()) + 240, data.to_dict(as_series=False)],
        ensure_ascii=False,
        allow_nan=False,
    )
    if len(sealed.encode()) > 2 * 1024**2:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "表格数据体积超过上限，请减少保留列或行数")
    result.ticket = base64.b64encode(box.encrypt(sealed, aad=binding.aad(ctx))).decode()
    result.rows = data.head(8).select(list(fields)).to_dicts()
    result.count = data.height
    return result


def consume(
    ctx: TenantContext,
    binding: Binding,
    ticket: str,
    fields: dict[str, Classification],
    limits: Limits,
    box: SecretBox,
    clock: UtcClock,
) -> pl.DataFrame:
    try:
        plain = box.decrypt(base64.b64decode(ticket, validate=True), aad=binding.aad(ctx))
        expires, columns = json.loads(plain)
        schema = structure(fields).schema
        if expires <= read_clock(clock).timestamp() or not isinstance(columns, dict) or set(columns) != set(schema):
            raise ValueError
        frame = pl.DataFrame({name: columns[name] for name in schema}, schema=schema)
    except ValueError, TypeError, SecretBoxDecryptError, pl.exceptions.PolarsError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Excel 输入已失效，请重新选择文件并确认") from None
    if frame.height > limits.source_max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "工作表超过输入行数上限")
    return frame
