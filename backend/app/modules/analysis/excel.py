"""运行前仅交还授权列的短时密封副本。没有文件存储、跨请求缓存或 AI 工具。"""

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from openpyxl.utils import get_column_letter
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import TenantContext
from app.auth.authorization import scope_filter_all
from app.auth.guard import UtcClock, read_clock
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_READ,
    ORG_DEPARTMENT_READ,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, SecretBoxDecryptError
from app.db.tenant.departments import Department
from app.engine.analytics.excel import ERROR_MESSAGES, SHEET_ROW, Layout, Selection
from app.engine.analytics.isolation import IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits
from app.modules.analysis.runs import RunTracker
from app.modules.analysis.schemas import (
    Classification,
    DepartmentMode,
    ExcelGridRow,
    ExcelInspection,
    ExcelMergedSpan,
    ExcelPreview,
)

_DEPARTMENT_INPUT = "_excel_department"
_RESOLVED = "_resolved_department"
_MATCHES = "_department_matches"


@dataclass(frozen=True)
class Binding:
    run: UUID
    node: str
    dataset: UUID
    version: int

    def aad(self, ctx: TenantContext) -> bytes:
        return (
            f"analysis.excel.v2/{ctx.tenant_id}/{ctx.require_human_account_id()}/{ctx.employee_id}/"
            f"{ctx.session_id}/{ctx.session_version}/{self.run}/{self.node}/{self.dataset}/{self.version}"
        ).encode()


def structure(fields: dict[str, Classification]) -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            **{k: pl.Float64 if v == "measure" else pl.String for k, v in fields.items()},
            ROW_DEPARTMENT: pl.String,
        }
    )


@dataclass(frozen=True)
class Departments:
    records: pl.DataFrame

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(self.records["uuid"].to_list())


_DIRECTORY_SCHEMA = dict.fromkeys(("uuid", "name", "path"), pl.String)
EMPTY = Departments(pl.DataFrame(schema=_DIRECTORY_SCHEMA))


async def departments(ctx: TenantContext, db: AsyncSession) -> Departments:
    visible = (
        sa.select(Department.id, Department.parent_id, Department.name)
        .where(
            scope_filter_all(
                ctx,
                (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
                domain_column=Department.id,
                owner_column=sa.null(),
            )
        )
        .cte()
    )
    # 从获授权的根向下拼接，不跨过不可见祖先，不把可见子树的首级当成根。
    # 名称中已有路径分隔符时只允许使用编号或唯一名称，以免不同层级合成同一串文字。
    segment = ~visible.c.name.contains("/")
    paths = (
        sa.select(visible.c.id, sa.cast(visible.c.name, sa.Text).label("path"))
        .where(visible.c.parent_id.is_(None), segment)
        .cte(recursive=True)
    )
    paths = paths.union_all(
        sa.select(visible.c.id, paths.c.path + "/" + visible.c.name)
        .join(paths, visible.c.parent_id == paths.c.id)
        .where(segment)
    )
    query = sa.select(sa.cast(visible.c.id, sa.String), visible.c.name, paths.c.path).outerjoin(
        paths, visible.c.id == paths.c.id
    )
    rows = await db.execute(query)
    return Departments(pl.DataFrame(rows.all(), schema=_DIRECTORY_SCHEMA, orient="row"))


def _row_hint(numbers: pl.Series) -> str:
    rows = "、".join(map(str, numbers.head(8).to_list()))
    return f"第 {rows} 行" + (f"等 {len(numbers)} 行" if len(numbers) > 8 else "")


def _resolve(frame: pl.DataFrame, directory: Departments, mode: DepartmentMode) -> pl.DataFrame:
    # 仅对交集内的部门做精确匹配。执行时还必须与预检时的部门编号相同，禁止同名改指。
    keys = (
        directory.records.lazy()
        .filter(pl.col(mode).is_not_null())
        .group_by(mode)
        .agg(pl.len().alias(_MATCHES), pl.col("uuid").first().alias(_RESOLVED))
        .rename({mode: _DEPARTMENT_INPUT})
    )
    checked = frame.lazy().join(keys, on=_DEPARTMENT_INPUT, how="left", validate="m:1", maintain_order="left").collect()
    ambiguous = checked.filter(pl.col(_MATCHES) > 1)[SHEET_ROW]
    missing = checked.filter(pl.col(_MATCHES).is_null())[SHEET_ROW]
    hints = []
    if len(ambiguous):
        hints.append(f"{_row_hint(ambiguous)}匹配到多个重名部门，请改用完整路径或部门编号。")
    if len(missing):
        hints.append(f"{_row_hint(missing)}无法匹配获授权的部门，请核对部门列、空格、匹配方式和部门权限。")
    if ROW_DEPARTMENT in frame.columns:
        changed = checked.filter((pl.col(_MATCHES) == 1) & (pl.col(ROW_DEPARTMENT) != pl.col(_RESOLVED)))[SHEET_ROW]
        if len(changed):
            hints.append(f"{_row_hint(changed)}的部门归属已变化，请重新核对文件。")
    if hints:
        raise AppError(ErrorCode.PERMISSION_DENIED, "".join(hints))
    return checked.with_columns(pl.col(_RESOLVED).alias(ROW_DEPARTMENT)).drop(_MATCHES, _RESOLVED)


def _parse(job: Job, payload: ExcelInspection) -> tuple[Layout, pl.DataFrame]:
    include_grid = not bool(payload.mapping or payload.department is not None or payload.department_mode is not None)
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
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立工作簿解析隔离") from None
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
    limits: Limits,
    payload: ExcelInspection,
    disconnected: Callable[[], Awaitable[bool]],
) -> tuple[Layout, pl.DataFrame]:
    # 与正式执行共用租户和账号并发名额。解析用独立作业号，不占用用户即将确认的运行号。
    job = Job(
        replace(limits, timeout_seconds=min(8, limits.timeout_seconds), memory_mb=min(128, limits.memory_mb), threads=1)
    )
    async with RunTracker(ctx, db, uuid4(), limits, None, candidate=True) as tracker:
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


_DEPARTMENT_HEADER_HINTS = ("department_id", "部门编号", "部门名称", "部门路径", "部门", "所属部门", "主部门")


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


def _match_headers(
    headers: list[str], separator: str, fields: dict[str, Classification]
) -> tuple[dict[str, int], int | None]:
    """按精确表头名或多行表头末级段唯一匹配模板字段与部门列。"""
    exact = {name: i for i, name in enumerate(headers, 1) if name}
    leaf_counts: dict[str, list[int]] = {}
    for i, name in enumerate(headers, 1):
        if not name:
            continue
        leaf = name.rsplit(separator, 1)[-1].strip()
        if leaf and leaf != name:
            leaf_counts.setdefault(leaf, []).append(i)
    unique_leaf = {leaf: idxs[0] for leaf, idxs in leaf_counts.items() if len(idxs) == 1}

    suggested: dict[str, int] = {}
    for field in fields:
        if field in exact:
            suggested[field] = exact[field]
        elif field in unique_leaf:
            suggested[field] = unique_leaf[field]

    dept_candidates: list[int] = []
    for hint in _DEPARTMENT_HEADER_HINTS:
        if hint in exact and exact[hint] not in dept_candidates:
            dept_candidates.append(exact[hint])
        elif hint in unique_leaf and unique_leaf[hint] not in dept_candidates:
            dept_candidates.append(unique_leaf[hint])
    department = dept_candidates[0] if len(dept_candidates) == 1 else None
    return suggested, department


def preview(
    ctx: TenantContext,
    payload: ExcelInspection,
    fields: dict[str, Classification],
    layout: Layout,
    frame: pl.DataFrame,
    allowed: Departments,
    box: SecretBox,
    clock: UtcClock,
) -> ExcelPreview:
    # 结构探测阶段（未提交映射）仅向本人返回 no-store 拼接表头与前 15 行网格；完成授权后仅返回授权字段预览与凭据。
    columns = layout.column_letters or [get_column_letter(i) for i in range(1, len(layout.headers) + 1)]
    suggested, dept_hint = _match_headers(layout.headers, payload.header_separator, fields)
    is_structure_only = not payload.mapping and payload.department is None and payload.department_mode is None
    result = ExcelPreview(
        sheets=layout.sheets,
        columns=columns,
        headers=layout.headers,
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
        suggested=suggested,
        department=dept_hint,
    )
    if is_structure_only:
        return result
    if layout.header_warning:
        raise AppError(ErrorCode.VALIDATION_FAILED, layout.header_warning)
    if frame.is_empty():
        raise AppError(ErrorCode.VALIDATION_FAILED, ERROR_MESSAGES["empty_data"])
    if payload.department_mode is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请选择部门匹配方式")
    mapping = payload.mapping
    positions = {payload.department, *mapping.values()}
    if (
        payload.sheet is None
        or payload.department is None
        or mapping.keys() != fields.keys()
        or len(positions) != len(fields) + 1
        or not positions <= set(range(1, len(layout.headers) + 1))
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "请为部门和每个授权字段分别选择不同的列")
    dept_expr = pl.col(str(payload.department)).cast(pl.String).str.strip_chars()
    data = (
        frame.lazy()
        .select(
            pl.col(SHEET_ROW),
            pl.when(dept_expr == "").then(None).otherwise(dept_expr).alias(_DEPARTMENT_INPUT),
            *(pl.col(str(mapping[k])).alias(k) for k in fields),
        )
        .collect()
    )
    data = _resolve(data, allowed, payload.department_mode)
    normalized_cols: list[pl.Expr] = []
    for name, kind in fields.items():
        non_empty = data.select(
            pl.col(SHEET_ROW),
            pl.col(name).cast(pl.String).str.strip_chars().alias("_raw"),
            _parse_numeric_expr(name).alias("_num"),
        ).filter(pl.col("_raw").is_not_null() & (pl.col("_raw") != ""))
        invalid_rows = non_empty.filter(pl.col("_num").is_null() | ~pl.col("_num").is_finite())[SHEET_ROW]
        is_number = non_empty.height > 0 and len(invalid_rows) == 0
        if kind == "measure":
            if non_empty.height == 0:
                raise AppError(ErrorCode.VALIDATION_FAILED, f"度量列「{name}」缺少有效数值")
            if len(invalid_rows) > 0:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"度量列「{name}」{_row_hint(invalid_rows)}不是有效有限数值，请检查列映射或单元格格式",
                )
            normalized_cols.append(_parse_numeric_expr(name).alias(name))
        else:
            normalized_cols.append(pl.col(name).cast(pl.String).alias(name))
        result.types[name] = "数值" if is_number else "文本"
    data = (
        data.with_columns(normalized_cols)
        .select([*fields, ROW_DEPARTMENT, SHEET_ROW, _DEPARTMENT_INPUT])
        .cast(structure(fields).schema)
    )
    binding = Binding(payload.run_id, payload.node_id, payload.dataset_id, payload.version)
    sealed = json.dumps(
        [int(read_clock(clock).timestamp()) + 240, payload.department_mode, data.to_dict(as_series=False)],
        ensure_ascii=False,
        allow_nan=False,
    )
    if len(sealed.encode()) > 2 * 1024**2:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "授权数据过大，请缩小文件范围")
    result.ticket = base64.b64encode(box.encrypt(sealed, aad=binding.aad(ctx))).decode()
    result.rows = data.head(8).select(list(fields)).to_dicts()
    result.count = data.height
    return result


def consume(
    ctx: TenantContext,
    binding: Binding,
    ticket: str,
    fields: dict[str, Classification],
    allowed: Departments,
    limits: Limits,
    box: SecretBox,
    clock: UtcClock,
) -> pl.DataFrame:
    try:
        plain = box.decrypt(base64.b64decode(ticket, validate=True), aad=binding.aad(ctx))
        expires, mode, columns = json.loads(plain)
        schema = {**structure(fields).schema, SHEET_ROW: pl.Int64, _DEPARTMENT_INPUT: pl.String}
        if (
            mode not in ("uuid", "name", "path")
            or expires <= read_clock(clock).timestamp()
            or list(columns) != list(schema)
        ):
            raise ValueError
        frame = pl.DataFrame(columns, schema=schema)
    except ValueError, TypeError, SecretBoxDecryptError, pl.exceptions.PolarsError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Excel 输入已失效，请重新选择文件并确认") from None
    if frame.height > limits.source_max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "工作表超过输入行数上限")
    return _resolve(frame, allowed, mode).drop(SHEET_ROW, _DEPARTMENT_INPUT)
