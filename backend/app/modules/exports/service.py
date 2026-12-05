# 本模块无 router.py：按 ADR 0004 与 #46 规定，正式导出接口按资源归属挂载在业务模块（如 users）路由上；
# 本模块不注册为 AI 工具：签定表禁止 AI 触发正式文件导出或绕过前端确认下载批量受限数据。
"""正式导出核心服务：数据源协议、资格分流、唯一 .xlsx 水印生成函数、异步任务执行与下载逐行对称复核。

设计边界（ADR 0004 / ADR 0014 §2 ※ / #46 / #56）：
1. 无独立 `router.py`：HTTP 接口挂载在各资源模块（如 `/tenant/users/exports`），本模块沉淀跨资源通用的
   导出协议、同步/异步分流、授权快照写入、文件路径唯一拼接处及下载逐行对称复核；
2. 不注册为 AI 工具：正式导出会产生完整批量文件，签定表禁止开放给 AI 智能体调用；
3. 同步与异步共用唯一生成函数 `_generate_export_into_job`，且文件路径仅允许在本模块 `_resolve_export_file_path` 拼接，
   任何日志、审计明细与对外错误响应均严禁包含物理文件路径或敏感字段原值。
"""

import contextlib
import hashlib
import hmac
import io
import json
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, BinaryIO, Final, Protocol
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import (
    TenantAuditAction,
    TenantContext,
    authorize_record,
    field_level,
    load_tenant_grants,
    refresh_tenant_grants,
    write_tenant_audit,
)
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    EXPORT_ASYNC_MAX_ROWS_KEY,
    EXPORT_FILE_RETENTION_DAYS_KEY,
    EXPORT_SYNC_MAX_ROWS_KEY,
)
from app.core.config_store import (
    ensure_tenant_config_loaded,
    get_config_value,
    get_tenant_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.exports import ExportJob, ExportJobStatus, ExportScope, ExportSnapshotRow
from app.modules.exports.schemas import (
    EXPORT_GENERATE_TASK_NAME,
    XLSX_MEDIA_TYPE,
    ExportGeneratePayload,
    ExportJobResponse,
)
from app.tasks.dispatch import enqueue_tenant_task
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

_EXPORT_BATCH_SIZE: Final[int] = 500
_STREAM_CHUNK_SIZE: Final[int] = 65_536
_EXPORT_NOT_FOUND_MESSAGE: Final[str] = "导出任务不存在"
_NO_EXPORT_DOMAIN_MESSAGE: Final[str] = "当前账号在任何部门域均无导出权限"
_EXPORT_PERM_CHANGED_REASON_CN: Final[str] = "导出权限已变化"
_EXPORT_ROW_LIMIT_REASON_CN: Final[str] = "行数超过上限"


@dataclass(frozen=True, slots=True)
class ExportColumnSpec:
    """正式导出表格单列声明。"""

    key: str
    header: str


@dataclass(frozen=True, slots=True)
class ExportRowRecord:
    """导出数据源产出的单行已脱敏单元格与逐行敏感字段快照载体。"""

    object_id: UUID
    domain_id: UUID
    cells: tuple[str, ...]
    field_levels: Mapping[str, FieldPolicyLevel]


@dataclass(frozen=True, slots=True)
class ExportObjectLiveState:
    """下载逐行对称复核时批量查询返回的业务对象当前存在性与所属部门域。"""

    object_id: UUID
    domain_id: UUID


class ExportDataSource[Q](Protocol):
    """正式导出数据源协议（由具体业务模块如 users.service 实现，严禁复制列表筛选逻辑）。"""

    @property
    def source_key(self) -> str: ...

    @property
    def read_permission(self) -> str: ...

    @property
    def export_permission(self) -> str: ...

    @property
    def default_file_stem(self) -> str: ...

    @property
    def ascii_fallback_filename(self) -> str: ...

    @property
    def columns(self) -> tuple[ExportColumnSpec, ...]: ...

    @property
    def field_keys(self) -> tuple[str, ...]: ...

    def normalize_query(self, query: Q) -> dict[str, object]: ...

    def parse_query(self, raw: Mapping[str, object]) -> Q: ...

    async def has_any_export_domain(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
    ) -> bool: ...

    async def count_eligible_rows(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: Q,
        *,
        scope: ExportScope,
    ) -> int: ...

    async def fetch_eligible_rows_batch(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: Q,
        *,
        scope: ExportScope,
        batch_offset: int,
        batch_limit: int,
    ) -> list[ExportRowRecord]: ...

    async def load_live_objects_by_ids(
        self,
        tenant_session: AsyncSession,
        object_ids: Sequence[UUID],
    ) -> dict[UUID, ExportObjectLiveState]: ...


_CURRENT_EXPORT_TENANT_ID: ContextVar[UUID | None] = ContextVar("current_export_tenant_id", default=None)


def get_export_sync_max_rows(tenant_id: UUID | None = None) -> int:
    effective_tid = tenant_id if tenant_id is not None else _CURRENT_EXPORT_TENANT_ID.get()
    value = (
        get_tenant_config_value(EXPORT_SYNC_MAX_ROWS_KEY, effective_tid)
        if effective_tid is not None
        else get_config_value(EXPORT_SYNC_MAX_ROWS_KEY)
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"配置项 {EXPORT_SYNC_MAX_ROWS_KEY} 必须为正整数")
    return value


def get_export_async_max_rows(tenant_id: UUID | None = None) -> int:
    effective_tid = tenant_id if tenant_id is not None else _CURRENT_EXPORT_TENANT_ID.get()
    value = (
        get_tenant_config_value(EXPORT_ASYNC_MAX_ROWS_KEY, effective_tid)
        if effective_tid is not None
        else get_config_value(EXPORT_ASYNC_MAX_ROWS_KEY)
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"配置项 {EXPORT_ASYNC_MAX_ROWS_KEY} 必须为正整数")
    return value


def get_export_file_retention_days(tenant_id: UUID | None = None) -> int:
    effective_tid = tenant_id if tenant_id is not None else _CURRENT_EXPORT_TENANT_ID.get()
    value = (
        get_tenant_config_value(EXPORT_FILE_RETENTION_DAYS_KEY, effective_tid)
        if effective_tid is not None
        else get_config_value(EXPORT_FILE_RETENTION_DAYS_KEY)
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"配置项 {EXPORT_FILE_RETENTION_DAYS_KEY} 必须为正整数")
    return value


def _resolve_export_file_path(
    storage_root: Path,
    *,
    tenant_id: UUID,
    export_id: UUID,
) -> tuple[str, Path]:
    """正式导出文件物理路径的唯一拼接处：`FILE_STORAGE_ROOT/tenants/<tenant_id>/exports/<export_id>.xlsx`。"""
    root_resolved = storage_root.resolve()
    rel_path = f"tenants/{tenant_id}/exports/{export_id}.xlsx"
    full_path = (root_resolved / rel_path).resolve()
    if not full_path.is_relative_to(root_resolved):
        raise RuntimeError("导出文件路径越界")
    return rel_path, full_path


def _sanitize_excel_text(value: str) -> str:
    return ILLEGAL_CHARACTERS_RE.sub("", value)


def _build_watermark_text(
    *,
    exporter_display_name: str,
    exporter_username: str,
    tenant_name: str,
    exported_at: datetime,
) -> str:
    ts = exported_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return f"导出人：{exporter_display_name}（{exporter_username}） 租户：{tenant_name} 导出时间：{ts}"


def _render_xlsx_bytes(
    *,
    sheet_title: str,
    watermark_text: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> bytes:
    wb = Workbook()
    ws = wb.active
    if ws is None:
        ws = wb.create_sheet()
    ws.title = _sanitize_excel_text(sheet_title)[:31] or "导出数据"

    # 每个工作表均写入页眉页脚水印与首行水印信息行
    for sheet in wb.worksheets:
        sheet.oddHeader.center.text = watermark_text
        sheet.oddFooter.center.text = watermark_text
        sheet.evenHeader.center.text = watermark_text
        sheet.evenFooter.center.text = watermark_text

    ws.cell(row=1, column=1, value=_sanitize_excel_text(watermark_text)).data_type = "s"
    for col_idx, header in enumerate(headers, start=1):
        ws.cell(row=2, column=col_idx, value=_sanitize_excel_text(header)).data_type = "s"

    for row_offset, row_cells in enumerate(rows, start=3):
        for col_idx, cell_val in enumerate(row_cells, start=1):
            clean_val = _sanitize_excel_text(cell_val)
            cell = ws.cell(row=row_offset, column=col_idx, value=clean_val)
            cell.data_type = "s"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_export_file_atomically(target_path: Path, data: bytes) -> tuple[int, str]:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{target_path.name}.{uuid4().hex}.tmp"
    digest = hashlib.sha256(data).hexdigest()
    try:
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return len(data), digest


def _to_export_job_response(job: ExportJob) -> ExportJobResponse:
    return ExportJobResponse(
        export_id=job.id,
        scope=ExportScope(job.scope),
        status=ExportJobStatus(job.status),
        row_count=job.row_count,
        file_name=job.file_name,
        created_at=job.created_at,
        finished_at=job.finished_at,
        expires_at=job.expires_at,
        error_message=job.error_message,
    )


async def _rollback_sessions(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


async def _load_exporter_identity(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    account_id: UUID,
    employee_id: UUID,
) -> tuple[str, str]:
    emp_name = (
        await tenant_session.execute(
            select(Employee.display_name).where(
                Employee.id == employee_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).scalar_one_or_none()
    acc_row = (
        await platform_session.execute(
            select(PlatformAccount.username, PlatformAccount.display_name).where(PlatformAccount.id == account_id)
        )
    ).one_or_none()
    if emp_name is None or acc_row is None:
        raise RuntimeError("导出发起人账号或员工资料不存在")
    username = str(acc_row[0])
    display_name = str(emp_name) if str(emp_name).strip() else str(acc_row[1])
    return display_name, username


async def _generate_export_into_job[Q](
    *,
    source: ExportDataSource[Q],
    fresh_ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    job: ExportJob,
    query: Q,
    scope: ExportScope,
    storage_root: Path,
    mode: str,
    actor_type: TenantAuditActorType,
    now: datetime,
    async_max_rows: int,
) -> Path | None:
    """同步与异步共用的唯一导出生成函数：以 fresh_ctx 逐批取数、写逐行授权快照、生成水印 .xlsx 并记录哈希与过期时间。"""
    collected: list[ExportRowRecord] = []
    if scope is ExportScope.CURRENT_PAGE:
        collected = await source.fetch_eligible_rows_batch(
            fresh_ctx,
            tenant_session,
            platform_session,
            query,
            scope=scope,
            batch_offset=0,
            batch_limit=_EXPORT_BATCH_SIZE,
        )
    else:
        offset = 0
        while True:
            batch = await source.fetch_eligible_rows_batch(
                fresh_ctx,
                tenant_session,
                platform_session,
                query,
                scope=scope,
                batch_offset=offset,
                batch_limit=_EXPORT_BATCH_SIZE,
            )
            if not batch:
                break
            collected.extend(batch)
            if len(collected) > async_max_rows:
                raise AppError(
                    ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
                    _EXPORT_ROW_LIMIT_REASON_CN,
                    detail={"row_count": len(collected), "limit": async_max_rows},
                )
            if len(batch) < _EXPORT_BATCH_SIZE:
                break
            offset += len(batch)

    actual_count = len(collected)
    if actual_count == 0:
        job.status = ExportJobStatus.EMPTY.value
        job.row_count = 0
        job.finished_at = now
        await tenant_session.flush()
        return None

    exporter_display_name, exporter_username = await _load_exporter_identity(
        tenant_session,
        platform_session,
        account_id=job.initiator_account_id,
        employee_id=job.initiator_employee_id,
    )
    watermark_text = _build_watermark_text(
        exporter_display_name=exporter_display_name,
        exporter_username=exporter_username,
        tenant_name=fresh_ctx.tenant_name,
        exported_at=now,
    )

    for idx, rec in enumerate(collected):
        tenant_session.add(
            ExportSnapshotRow(
                export_job_id=job.id,
                row_index=idx,
                object_id=rec.object_id,
                domain_id=rec.domain_id,
                field_levels={fkey: lvl.value for fkey, lvl in rec.field_levels.items()},
            )
        )
    await tenant_session.flush()

    xlsx_bytes = _render_xlsx_bytes(
        sheet_title=source.default_file_stem,
        watermark_text=watermark_text,
        headers=[col.header for col in source.columns],
        rows=[rec.cells for rec in collected],
    )
    rel_path, full_path = _resolve_export_file_path(
        storage_root,
        tenant_id=fresh_ctx.tenant_id,
        export_id=job.id,
    )
    file_size, file_sha256 = _write_export_file_atomically(full_path, xlsx_bytes)

    token = _CURRENT_EXPORT_TENANT_ID.set(fresh_ctx.tenant_id)
    try:
        retention_days = get_export_file_retention_days()
    finally:
        _CURRENT_EXPORT_TENANT_ID.reset(token)
    date_tag = now.astimezone(UTC).strftime("%Y%m%d_%H%M%S")
    job.status = ExportJobStatus.READY.value
    job.row_count = actual_count
    job.file_rel_path = rel_path
    job.file_size = file_size
    job.file_sha256 = file_sha256
    job.file_name = f"{source.default_file_stem}_{date_tag}.xlsx"
    job.watermark_text = watermark_text
    job.finished_at = now
    job.expires_at = now + timedelta(days=retention_days)
    job.error_message = None
    await tenant_session.flush()

    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.EXPORT_GENERATED,
        actor_type=actor_type,
        actor_account_id=job.initiator_account_id if actor_type is TenantAuditActorType.ACCOUNT else None,
        actor_employee_id=job.initiator_employee_id if actor_type is TenantAuditActorType.ACCOUNT else None,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="export_job",
        target_id=job.id,
        detail={
            "source_key": source.source_key,
            "scope": scope.value,
            "row_count": actual_count,
            "file_size": file_size,
            "file_sha256": file_sha256,
            "mode": mode,
        },
    )
    return full_path


# 不注册为 AI 工具：正式导出会产生完整批量受限文件，签定表禁止开放给 AI 智能体。
async def create_export[Q](
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    source: ExportDataSource[Q],
    scope: ExportScope,
    query: Q,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> tuple[int, ExportJobResponse]:
    """创建正式导出任务：按实时资格过滤分流 empty(201) / 同步 ready(201) / 异步 queued(202) / 超限(422)。"""
    written_file: Path | None = None
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=source.export_permission,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        if not await source.has_any_export_domain(fresh_ctx, tenant_session):
            raise AppError(ErrorCode.PERMISSION_DENIED, _NO_EXPORT_DOMAIN_MESSAGE)

        token = _CURRENT_EXPORT_TENANT_ID.set(fresh_ctx.tenant_id)
        try:
            sync_max = get_export_sync_max_rows()
            async_max = get_export_async_max_rows()
        finally:
            _CURRENT_EXPORT_TENANT_ID.reset(token)
        normalized = source.normalize_query(query)
        normalized_json = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

        eligible_count = await source.count_eligible_rows(
            fresh_ctx,
            tenant_session,
            platform_session,
            query,
            scope=scope,
        )

        if scope is not ExportScope.CURRENT_PAGE and eligible_count > async_max:
            raise AppError(
                ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
                f"符合条件的记录共 {eligible_count} 行，超过单次导出上限 {async_max} 行，请缩小筛选条件后重试",
                detail={"row_count": eligible_count, "limit": async_max},
            )

        export_id = uuid4()
        if eligible_count == 0:
            job = ExportJob(
                id=export_id,
                source_key=source.source_key,
                scope=scope.value,
                normalized_query=normalized,
                initiator_account_id=fresh_ctx.account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                status=ExportJobStatus.EMPTY.value,
                row_count=0,
                created_at=now,
                finished_at=now,
            )
            tenant_session.add(job)
            await tenant_session.flush()
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.EXPORT_CREATED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="export_job",
                target_id=job.id,
                detail={
                    "source_key": source.source_key,
                    "scope": scope.value,
                    "normalized_query": normalized_json,
                    "row_count": 0,
                    "mode": "empty",
                },
            )
            resp = _to_export_job_response(job)
            await tenant_session.commit()
            await platform_session.rollback()
            return 201, resp

        if scope is ExportScope.CURRENT_PAGE or eligible_count <= sync_max:
            job = ExportJob(
                id=export_id,
                source_key=source.source_key,
                scope=scope.value,
                normalized_query=normalized,
                initiator_account_id=fresh_ctx.account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                status=ExportJobStatus.RUNNING.value,
                row_count=eligible_count,
                created_at=now,
            )
            tenant_session.add(job)
            await tenant_session.flush()
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.EXPORT_CREATED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="export_job",
                target_id=job.id,
                detail={
                    "source_key": source.source_key,
                    "scope": scope.value,
                    "normalized_query": normalized_json,
                    "row_count": eligible_count,
                    "mode": "sync",
                },
            )
            written_file = await _generate_export_into_job(
                source=source,
                fresh_ctx=fresh_ctx,
                tenant_session=tenant_session,
                platform_session=platform_session,
                job=job,
                query=query,
                scope=scope,
                storage_root=storage_root,
                mode="sync",
                actor_type=TenantAuditActorType.ACCOUNT,
                now=now,
                async_max_rows=async_max,
            )
            resp = _to_export_job_response(job)
            await tenant_session.commit()
            await platform_session.rollback()
            return 201, resp

        business_op_id = uuid4()
        job = ExportJob(
            id=export_id,
            source_key=source.source_key,
            scope=scope.value,
            normalized_query=normalized,
            initiator_account_id=fresh_ctx.account_id,
            initiator_employee_id=fresh_ctx.employee_id,
            status=ExportJobStatus.QUEUED.value,
            row_count=eligible_count,
            business_op_id=business_op_id,
            created_at=now,
        )
        tenant_session.add(job)
        await tenant_session.flush()

        await enqueue_tenant_task(
            tenant_session,
            task=EXPORT_GENERATE_TASK_NAME,
            payload=ExportGeneratePayload(
                payload_version=1,
                tenant_id=fresh_ctx.tenant_id,
                export_id=job.id,
            ),
            business_op_id=business_op_id,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EXPORT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="export_job",
            target_id=job.id,
            detail={
                "source_key": source.source_key,
                "scope": scope.value,
                "normalized_query": normalized_json,
                "row_count": eligible_count,
                "mode": "async",
            },
        )
        resp = _to_export_job_response(job)
        await tenant_session.commit()
        await platform_session.rollback()
        return 202, resp
    except BaseException:
        if written_file is not None:
            with contextlib.suppress(OSError):
                written_file.unlink()
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：查询导出任务进度仅供发起人前端轮询下载使用。
async def get_export_job(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    source_key: str,
    export_id: UUID,
) -> ExportJobResponse:
    """查询本人发起的导出任务状态（不存在或非本人发起一律返回 404 NOT_FOUND）。"""
    job = (
        await tenant_session.execute(
            select(ExportJob).where(
                ExportJob.id == export_id,
                ExportJob.source_key == source_key,
            )
        )
    ).scalar_one_or_none()
    if job is None or job.initiator_account_id != ctx.account_id:
        raise AppError(ErrorCode.NOT_FOUND, _EXPORT_NOT_FOUND_MESSAGE)
    return _to_export_job_response(job)


def _iter_file_chunks(fp: BinaryIO) -> Iterator[bytes]:
    try:
        while True:
            chunk = fp.read(_STREAM_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk
    finally:
        fp.close()


# 不注册为 AI 工具：导出文件下载需经逐行实时授权复核并向浏览器流式返回二进制文件。
async def download_export_file[Q](
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    source: ExportDataSource[Q],
    export_id: UUID,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> StreamingResponse:
    """按固定顺序执行下载对称复核：归属 -> ready -> 未过期 -> 实时批量逐行复核 -> SHA-256 -> 流式返回。"""
    committed_denial = False
    open_fp: BinaryIO | None = None
    try:
        job = (
            await tenant_session.execute(
                select(ExportJob).where(
                    ExportJob.id == export_id,
                    ExportJob.source_key == source.source_key,
                )
            )
        ).scalar_one_or_none()
        # 1. 任务存在且发起人为当前账号、当前租户（否则 NOT_FOUND）
        if job is None or job.initiator_account_id != ctx.account_id:
            raise AppError(ErrorCode.NOT_FOUND, _EXPORT_NOT_FOUND_MESSAGE)

        # 2. 状态必须为 ready（否则 EXPORT_NOT_READY，detail.status）
        if job.status != ExportJobStatus.READY.value:
            raise AppError(
                ErrorCode.EXPORT_NOT_READY,
                "导出文件尚未生成完成，请稍后重试",
                detail={"status": job.status},
            )

        # 3. 未过期核对（否则 EXPORT_STALE，reason=expired）
        now = read_clock(clock)
        if job.expires_at is None or now >= job.expires_at:
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.EXPORT_DOWNLOAD_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=ctx.account_id,
                actor_employee_id=ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason="expired",
                target_type="export_job",
                target_id=job.id,
                detail={
                    "source_key": job.source_key,
                    "scope": job.scope,
                    "reason": "expired",
                },
            )
            await tenant_session.commit()
            await platform_session.rollback()
            committed_denial = True
            raise AppError(
                ErrorCode.EXPORT_STALE,
                "导出文件已过期，请按当前权限重新生成",
                detail={"reason": "expired"},
            )

        # 4. 以发起人当前授权（fresh=True）对快照逐行批量对称复核（单次批量 SQL 取当前对象状态，禁止逐行 SQL）
        fresh_ctx = await refresh_tenant_grants(
            ctx,
            tenant_session,
            platform_session=platform_session,
        )
        snapshot_rows = list(
            (
                await tenant_session.execute(
                    select(ExportSnapshotRow)
                    .where(ExportSnapshotRow.export_job_id == job.id)
                    .order_by(ExportSnapshotRow.row_index.asc())
                )
            )
            .scalars()
            .all()
        )
        object_ids = [snap.object_id for snap in snapshot_rows]
        live_objects = await source.load_live_objects_by_ids(tenant_session, object_ids) if object_ids else {}

        stale_reason: str | None = None
        for snap in snapshot_rows:
            live_obj = live_objects.get(snap.object_id)
            if live_obj is None:
                stale_reason = "rows_changed"
                break
            cur_domain_id = live_obj.domain_id
            if not authorize_record(
                fresh_ctx,
                source.read_permission,
                domain_id=cur_domain_id,
                owner_employee_id=snap.object_id,
            ) or not authorize_record(
                fresh_ctx,
                source.export_permission,
                domain_id=cur_domain_id,
                owner_employee_id=snap.object_id,
            ):
                stale_reason = "authorization_changed"
                break

            field_degraded = False
            for fkey, raw_snap_level in snap.field_levels.items():
                snap_level = FieldPolicyLevel(str(raw_snap_level))
                cur_level = field_level(
                    fresh_ctx,
                    fkey,
                    domain_id=cur_domain_id,
                    owner_employee_id=snap.object_id,
                )
                if not is_field_level_at_least(cur_level, snap_level):
                    field_degraded = True
                    break
            if field_degraded:
                stale_reason = "authorization_changed"
                break

        if stale_reason is not None:
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.EXPORT_DOWNLOAD_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=ctx.account_id,
                actor_employee_id=ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason=stale_reason,
                target_type="export_job",
                target_id=job.id,
                detail={
                    "source_key": job.source_key,
                    "scope": job.scope,
                    "reason": stale_reason,
                },
            )
            await tenant_session.commit()
            await platform_session.rollback()
            committed_denial = True
            msg = (
                "导出包含的记录已变更或被删除，请按当前数据重新生成"
                if stale_reason == "rows_changed"
                else "您的访问或导出权限已变化，旧导出文件不可下载，请按当前权限重新生成"
            )
            raise AppError(
                ErrorCode.EXPORT_STALE,
                msg,
                detail={"reason": stale_reason},
            )

        # 5. 文件存在性与 SHA-256 完整性核对（绑定同一打开句柄，日志仅记 export_id，绝不记录文件路径）
        _rel_path, full_path = _resolve_export_file_path(
            storage_root,
            tenant_id=ctx.tenant_id,
            export_id=job.id,
        )
        try:
            open_fp = full_path.open("rb")
        except OSError:
            logger.error(
                "导出文件缺失或无法打开",
                extra={"export_id": str(job.id), "tenant_id": str(ctx.tenant_id)},
            )
            raise AppError(ErrorCode.INTERNAL_ERROR, "导出文件读取失败，请重新发起导出") from None

        hasher = hashlib.sha256()
        while True:
            chunk = open_fp.read(_STREAM_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
        actual_sha256 = hasher.hexdigest()
        if not job.file_sha256 or not hmac.compare_digest(actual_sha256, job.file_sha256):
            open_fp.close()
            open_fp = None
            logger.error(
                "导出文件 SHA-256 完整性校验不匹配",
                extra={"export_id": str(job.id), "tenant_id": str(ctx.tenant_id)},
            )
            raise AppError(ErrorCode.INTERNAL_ERROR, "导出文件完整性校验失败，请重新发起导出")

        open_fp.seek(0)

        # 6. 写入下载成功审计并流式返回（RFC 5987 中文文件名）
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EXPORT_DOWNLOADED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="export_job",
            target_id=job.id,
            detail={
                "source_key": job.source_key,
                "scope": job.scope,
                "row_count": job.row_count or 0,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()

        display_file_name = job.file_name or f"{source.default_file_stem}.xlsx"
        encoded_file_name = quote(display_file_name, safe="")
        headers = {
            "Content-Disposition": (
                f"attachment; filename=\"{source.ascii_fallback_filename}\"; filename*=UTF-8''{encoded_file_name}"
            )
        }
        stream_fp = open_fp
        open_fp = None
        return StreamingResponse(
            _iter_file_chunks(stream_fp),
            media_type=XLSX_MEDIA_TYPE,
            headers=headers,
        )
    except BaseException:
        if open_fp is not None:
            with contextlib.suppress(OSError):
                open_fp.close()
        if not committed_denial:
            await _rollback_sessions(tenant_session, platform_session)
        raise


# 数据源注册表（供异步生成任务按 job.source_key 分派到对应资源模块的数据源实现）
_REGISTERED_SOURCES: dict[str, ExportDataSource[Any]] = {}


def register_export_data_source[Q](source: ExportDataSource[Q]) -> None:
    """登记正式导出数据源实现（重复登记同 source_key 且同一类型实例时幂等）。"""
    existing = _REGISTERED_SOURCES.get(source.source_key)
    if existing is not None and type(existing) is not type(source):
        raise ValueError(f"导出数据源重复登记：{source.source_key}")
    _REGISTERED_SOURCES[source.source_key] = source


def get_export_data_source(source_key: str) -> ExportDataSource[Any]:
    source = _REGISTERED_SOURCES.get(source_key)
    if source is None:
        raise KeyError(f"未登记的导出数据源：{source_key}")
    return source


# 不注册为 AI 工具：供 Procrastinate 异步任务薄封装调用的后台导出执行函数。
async def execute_export_generate_task(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: ExportGeneratePayload,
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> bool:
    """执行 `exports.generate` 异步导出任务：非 queued 幂等跳过，实时重算发起人授权，超限或失权标 failed。"""
    written_file: Path | None = None
    async with (
        platform_session_factory() as platform_session,
        open_tenant_session(
            payload.tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session,
    ):
        if platform_session.in_transaction():
            await platform_session.rollback()
        await ensure_tenant_config_loaded(payload.tenant_id, tenant_session=tenant_session)

        # 阶段 1：锁定导出任务行，已非 queued 则幂等安静结束；否则推进为 running 提交可见进度
        job = (
            await tenant_session.execute(
                select(ExportJob)
                .where(ExportJob.id == payload.export_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if job is None or job.status != ExportJobStatus.QUEUED.value:
            await tenant_session.rollback()
            return False

        job.status = ExportJobStatus.RUNNING.value
        await tenant_session.commit()

        # 阶段 2：在 fresh=True 下实时核对发起人当前账号、成员关系、套餐与导出资格并生成文件
        try:
            now = read_clock(clock)
            job = (
                await tenant_session.execute(
                    select(ExportJob)
                    .where(ExportJob.id == payload.export_id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if job is None or job.status != ExportJobStatus.RUNNING.value:
                await tenant_session.rollback()
                return False

            source = get_export_data_source(job.source_key)

            p_row = (
                await platform_session.execute(
                    select(Tenant, Plan, PlatformAccount, TenantMembership)
                    .outerjoin(Plan, Plan.id == Tenant.plan_id)
                    .outerjoin(PlatformAccount, PlatformAccount.id == job.initiator_account_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == Tenant.id)
                        & (TenantMembership.account_id == job.initiator_account_id),
                    )
                    .where(Tenant.id == payload.tenant_id)
                )
            ).one_or_none()

            emp_exists = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.id == job.initiator_employee_id,
                        Employee.account_id == job.initiator_account_id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()

            permission_lost = False
            live_plan_permissions: frozenset[str] = frozenset()
            tenant_code = ""
            tenant_name = ""
            if p_row is None or emp_exists is None:
                permission_lost = True
            else:
                tenant_obj, plan_obj, acc_obj, memb_obj = p_row
                if (
                    plan_obj is None
                    or acc_obj is None
                    or acc_obj.status is not PlatformAccountStatus.ACTIVE
                    or memb_obj is None
                    or memb_obj.status is not TenantMembershipStatus.ACTIVE
                ):
                    permission_lost = True
                else:
                    tenant_code = tenant_obj.code
                    tenant_name = tenant_obj.name
                    live_plan_permissions = frozenset(plan_obj.permission_codes)
                    if (
                        source.read_permission not in live_plan_permissions
                        or source.export_permission not in live_plan_permissions
                    ):
                        permission_lost = True

            fresh_ctx: TenantContext | None = None
            if not permission_lost:
                fresh_grants = await load_tenant_grants(
                    tenant_session,
                    tenant_id=payload.tenant_id,
                    employee_id=job.initiator_employee_id,
                    plan_permissions=live_plan_permissions,
                    cache=None,
                    fresh=True,
                )
                fresh_ctx = TenantContext(
                    tenant_id=payload.tenant_id,
                    tenant_code=tenant_code,
                    tenant_name=tenant_name,
                    account_id=job.initiator_account_id,
                    employee_id=job.initiator_employee_id,
                    session_id=uuid4(),
                    session_version=1,
                    plan_permissions=live_plan_permissions,
                    request_id=None,
                    grants=fresh_grants,
                )
                if not await source.has_any_export_domain(fresh_ctx, tenant_session):
                    permission_lost = True

            if permission_lost or fresh_ctx is None:
                job.status = ExportJobStatus.FAILED.value
                job.error_message = _EXPORT_PERM_CHANGED_REASON_CN
                job.finished_at = now
                await write_tenant_audit(
                    tenant_session,
                    action=TenantAuditAction.EXPORT_FAILED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=job.initiator_account_id,
                    actor_employee_id=job.initiator_employee_id,
                    outcome=TenantAuditOutcome.ALLOWED,
                    target_type="export_job",
                    target_id=job.id,
                    detail={
                        "source_key": job.source_key,
                        "scope": job.scope,
                        "reason": "authorization_changed",
                    },
                )
                await tenant_session.commit()
                await platform_session.rollback()
                return False

            parsed_query = source.parse_query(job.normalized_query)
            scope = ExportScope(job.scope)
            token = _CURRENT_EXPORT_TENANT_ID.set(fresh_ctx.tenant_id)
            try:
                async_max = get_export_async_max_rows()
            finally:
                _CURRENT_EXPORT_TENANT_ID.reset(token)
            live_count = await source.count_eligible_rows(
                fresh_ctx,
                tenant_session,
                platform_session,
                parsed_query,
                scope=scope,
            )
            if live_count > async_max:
                job.status = ExportJobStatus.FAILED.value
                job.error_message = _EXPORT_ROW_LIMIT_REASON_CN
                job.finished_at = now
                await write_tenant_audit(
                    tenant_session,
                    action=TenantAuditAction.EXPORT_FAILED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=job.initiator_account_id,
                    actor_employee_id=job.initiator_employee_id,
                    outcome=TenantAuditOutcome.ALLOWED,
                    target_type="export_job",
                    target_id=job.id,
                    detail={
                        "source_key": job.source_key,
                        "scope": job.scope,
                        "reason": "row_limit_exceeded",
                    },
                )
                await tenant_session.commit()
                await platform_session.rollback()
                return False

            try:
                written_file = await _generate_export_into_job(
                    source=source,
                    fresh_ctx=fresh_ctx,
                    tenant_session=tenant_session,
                    platform_session=platform_session,
                    job=job,
                    query=parsed_query,
                    scope=scope,
                    storage_root=storage_root,
                    mode="async",
                    actor_type=TenantAuditActorType.ACCOUNT,
                    now=now,
                    async_max_rows=async_max,
                )
            except AppError as exc:
                if exc.code is ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED:
                    await tenant_session.rollback()
                    await platform_session.rollback()
                    reloaded = await tenant_session.get(ExportJob, payload.export_id)
                    if reloaded is not None:
                        reloaded.status = ExportJobStatus.FAILED.value
                        reloaded.error_message = _EXPORT_ROW_LIMIT_REASON_CN
                        reloaded.finished_at = now
                        await write_tenant_audit(
                            tenant_session,
                            action=TenantAuditAction.EXPORT_FAILED,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            actor_account_id=reloaded.initiator_account_id,
                            actor_employee_id=reloaded.initiator_employee_id,
                            outcome=TenantAuditOutcome.ALLOWED,
                            target_type="export_job",
                            target_id=reloaded.id,
                            detail={
                                "source_key": reloaded.source_key,
                                "scope": reloaded.scope,
                                "reason": "row_limit_exceeded",
                            },
                        )
                        await tenant_session.commit()
                    return False
                raise

            await tenant_session.commit()
            await platform_session.rollback()
            return True
        except BaseException:
            if written_file is not None:
                with contextlib.suppress(OSError):
                    written_file.unlink()
            await _rollback_sessions(tenant_session, platform_session)
            raise


__all__ = [
    "ExportColumnSpec",
    "ExportDataSource",
    "ExportObjectLiveState",
    "ExportRowRecord",
    "create_export",
    "download_export_file",
    "execute_export_generate_task",
    "get_export_async_max_rows",
    "get_export_data_source",
    "get_export_file_retention_days",
    "get_export_job",
    "get_export_sync_max_rows",
    "register_export_data_source",
]
