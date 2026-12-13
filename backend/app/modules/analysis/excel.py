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
from app.engine.analytics.excel import Layout, Selection
from app.engine.analytics.isolation import IsolationError, Job, LimitExceeded, WorkerCrashed
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits
from app.modules.analysis.runs import RunTracker
from app.modules.analysis.schemas import Classification, ExcelInspection, ExcelPreview


@dataclass(frozen=True)
class Binding:
    run: UUID
    node: str
    dataset: UUID
    version: int

    def aad(self, ctx: TenantContext) -> bytes:
        return (
            f"analysis.excel.v1/{ctx.tenant_id}/{ctx.require_human_account_id()}/{ctx.employee_id}/"
            f"{ctx.session_id}/{ctx.session_version}/{self.run}/{self.node}/{self.dataset}/{self.version}"
        ).encode()


def structure(fields: dict[str, Classification]) -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            **{k: pl.Float64 if v == "measure" else pl.String for k, v in fields.items()},
            ROW_DEPARTMENT: pl.String,
        }
    )


async def departments(ctx: TenantContext, db: AsyncSession) -> frozenset[str]:
    query = sa.select(sa.cast(Department.id, sa.String)).where(
        scope_filter_all(
            ctx,
            (ANALYSIS_DATASET_READ, ORG_DEPARTMENT_READ, ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
            domain_column=Department.id,
            owner_column=sa.null(),
        )
    )
    return frozenset(str(key) for key in await db.scalars(query))


def _authorize(frame: pl.DataFrame, allowed: frozenset[str]) -> None:
    keys = frame[ROW_DEPARTMENT]
    if frame.is_empty() or keys.null_count() or not keys.is_in(list(allowed)).all():
        raise AppError(ErrorCode.PERMISSION_DENIED, "有部门编号为空、无效或不在授权范围内，请核对整张表")


def _parse(job: Job, payload: ExcelInspection) -> tuple[Layout, pl.DataFrame]:
    try:
        raw = base64.b64decode(payload.xlsx, validate=True)
        selection = Selection(sheet=payload.sheet, header=payload.header, rows=min(10000, job.limits.source_max_rows))
        with job, job.process("excel") as pipe:
            pipe.send(selection.model_dump_json().encode())
            pipe.send(raw)
            layout = Layout.model_validate_json(pipe.receive())
            frame = pipe.read_frame(selection.rows) if payload.sheet else pl.DataFrame()
            return layout, frame
    except IsolationError:
        raise AppError(ErrorCode.ANALYSIS_ISOLATION, "无法建立工作簿解析隔离") from None
    except LimitExceeded:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "工作簿超过解析上限，请缩小范围") from None
    except TimeoutError:
        raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "工作簿解析超时") from None
    except ValueError, WorkerCrashed:
        raise AppError(
            ErrorCode.VALIDATION_FAILED, "请检查工作表和表头，仅支持无宏、公式和外部链接的 .xlsx 文件"
        ) from None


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


def preview(
    ctx: TenantContext,
    payload: ExcelInspection,
    fields: dict[str, Classification],
    layout: Layout,
    frame: pl.DataFrame,
    allowed: frozenset[str],
    box: SecretBox,
    clock: UtcClock,
) -> ExcelPreview:
    # 任意数据行都可能被指定为表头。未授权前只返回列序号和命中模板的建议，不返回原始表头。
    indexes = {name: i for i, name in enumerate(layout.headers, 1)}
    result = ExcelPreview(
        sheets=layout.sheets,
        columns=[get_column_letter(i) for i in range(1, len(indexes) + 1)],
        suggested={k: indexes[k] for k in fields if k in indexes},
        department=indexes.get("department_id") or indexes.get("部门编号"),
    )
    if not payload.mapping and payload.department is None:
        return result
    mapping = payload.mapping
    positions = {payload.department, *mapping.values()}
    if (
        payload.sheet is None
        or payload.department is None
        or mapping.keys() != fields.keys()
        or len(positions) != len(fields) + 1
        or not positions <= set(range(1, frame.width + 1))
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "请为部门编号和每个授权字段分别选择不同的列")
    data = (
        frame.lazy()
        .select(
            pl.col(str(payload.department)).alias(ROW_DEPARTMENT),
            *(pl.col(str(mapping[k])).alias(k) for k in fields),
        )
        .collect()
    )
    _authorize(data, allowed)
    for name, kind in fields.items():
        values = data[name].drop_nulls()
        numeric = values.cast(pl.Float64, strict=False)
        number = bool(len(values)) and not numeric.null_count() and numeric.is_finite().all()
        if kind == "measure" and not number:
            raise AppError(ErrorCode.VALIDATION_FAILED, "度量列须包含数值，且所有非空值都必须是有限数值")
        result.types[name] = "数值" if number else "文本"
    data = data.select([*fields, ROW_DEPARTMENT]).cast(structure(fields).schema)
    binding = Binding(payload.run_id, payload.node_id, payload.dataset_id, payload.version)
    sealed = json.dumps(
        [int(read_clock(clock).timestamp()) + 240, data.to_dict(as_series=False)], ensure_ascii=False, allow_nan=False
    )
    if len(sealed.encode()) > 2 * 1024**2:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "授权数据过大，请缩小文件范围")
    result.ticket = base64.b64encode(box.encrypt(sealed, aad=binding.aad(ctx))).decode()
    result.rows = data.head(8).drop(ROW_DEPARTMENT).to_dicts()
    result.count = data.height
    return result


def consume(
    ctx: TenantContext,
    binding: Binding,
    ticket: str,
    fields: dict[str, Classification],
    allowed: frozenset[str],
    limits: Limits,
    box: SecretBox,
    clock: UtcClock,
) -> pl.DataFrame:
    try:
        plain = box.decrypt(base64.b64decode(ticket, validate=True), aad=binding.aad(ctx))
        expires, columns = json.loads(plain)
        schema = structure(fields).schema
        if expires <= read_clock(clock).timestamp() or list(columns) != list(schema):
            raise ValueError
        frame = pl.DataFrame(columns, schema=schema)
    except ValueError, TypeError, SecretBoxDecryptError, pl.exceptions.PolarsError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "Excel 输入已失效，请重新选择文件并确认") from None
    if frame.height > limits.source_max_rows:
        raise AppError(ErrorCode.ANALYSIS_LIMIT, "工作表超过输入行数上限")
    _authorize(frame, allowed)
    return frame
