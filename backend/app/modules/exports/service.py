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
import io
import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol
from uuid import UUID, uuid4

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, WriteOnlyCell
from sqlalchemy import event, insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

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
    EXPORT_ARCHIVE_MAX_ROWS_KEY,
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
from app.core.settings import FileDeliveryMode
from app.db.audit_partitioning import SHANGHAI_TZ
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
from app.modules.files import service as files_service
from app.modules.files.schemas import FileCategory
from app.tasks.dispatch import (
    SAFE_TECHNICAL_FAILURE_MESSAGE,
    PreparedTenantRetry,
    TaskCenterMeta,
    enqueue_tenant_task,
    mark_failed,
    mark_succeeded,
    prepare_tenant_task_retry,
    report_progress,
)
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

_EXPORT_BATCH_SIZE: Final[int] = 500
_EXPORT_NOT_FOUND_MESSAGE: Final[str] = "导出任务不存在"
_NO_EXPORT_DOMAIN_MESSAGE: Final[str] = "当前账号在任何部门域均无导出权限"
_EXPORT_PERM_CHANGED_REASON_CN: Final[str] = "导出权限已变化"
_EXPORT_QUOTA_EXCEEDED_REASON_CN: Final[str] = "本租户存储空间已达到套餐上限，请清理文件后重试"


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
    """下载逐行对称复核时批量查询返回的业务对象当前存在性、所属部门域与归属员工编号。

    owner_employee_id 必填：无“本人”归属语义的业务对象显式传 None，使“仅本人”范围恒不命中。
    """

    object_id: UUID
    domain_id: UUID
    owner_employee_id: UUID | None


class ExportDataSource[Q](Protocol):
    """正式导出数据源协议（由各业务模块实现，严禁复制列表筛选逻辑）。"""

    @property
    def source_key(self) -> str: ...

    @property
    def task_kind(self) -> str: ...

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

    def iter_eligible_batches(
        self,
        ctx: TenantContext,
        tenant_session: AsyncSession,
        platform_session: AsyncSession,
        query: Q,
        *,
        scope: ExportScope,
        batch_size: int,
    ) -> AsyncGenerator[list[ExportRowRecord]]: ...

    async def load_live_objects_by_ids(
        self,
        tenant_session: AsyncSession,
        object_ids: Sequence[UUID],
    ) -> dict[UUID, ExportObjectLiveState]: ...


_CURRENT_EXPORT_TENANT_ID: ContextVar[UUID | None] = ContextVar("current_export_tenant_id", default=None)


def _row_limit_reason(scope: ExportScope) -> str:
    # 全量归档没有可调的筛选条件。
    if scope is ExportScope.TENANT_ARCHIVE:
        return "行数超过上限"
    return "行数超过上限，请缩小筛选条件后重试"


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


def get_export_archive_max_rows(tenant_id: UUID | None = None) -> int:
    effective_tid = tenant_id if tenant_id is not None else _CURRENT_EXPORT_TENANT_ID.get()
    value = (
        get_tenant_config_value(EXPORT_ARCHIVE_MAX_ROWS_KEY, effective_tid)
        if effective_tid is not None
        else get_config_value(EXPORT_ARCHIVE_MAX_ROWS_KEY)
    )
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"配置项 {EXPORT_ARCHIVE_MAX_ROWS_KEY} 必须为正整数")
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


def _sanitize_excel_text(value: str) -> str:
    return ILLEGAL_CHARACTERS_RE.sub("", value)


def format_export_datetime(value: datetime | None) -> str:
    """将导出时间戳统一格式化为北京时间（Asia/Shanghai，显式附带 UTC+8 标识）。"""
    if value is None:
        return ""
    return value.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S (UTC+8)")


def build_watermark_text(
    *,
    exporter_display_name: str,
    exporter_username: str,
    tenant_name: str,
    exported_at: datetime,
) -> str:
    """构造正式导出与审计导出共用的统一中文水印文案（北京时间）。"""
    ts = format_export_datetime(exported_at)
    return f"导出人：{exporter_display_name}（{exporter_username}） 租户：{tenant_name} 导出时间：{ts}"


@dataclass(frozen=True, slots=True)
class _XlsxWriter:
    append: Callable[[Sequence[str]], None]
    workbook: Workbook
    watermark_text: str

    def finish(self) -> bytes:
        buf = io.BytesIO()
        self.workbook.save(buf)
        return buf.getvalue()


@contextlib.contextmanager
def _watermarked_workbook(*, sheet_title: str, watermark_text: str, headers: Sequence[str]) -> Generator[_XlsxWriter]:
    """正式导出与审计共用。工作表临时文件的生命周期覆盖取数、追加与压缩。"""
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=_sanitize_excel_text(sheet_title)[:31] or "导出数据")
    for mark in (ws.oddHeader, ws.oddFooter, ws.evenHeader, ws.evenFooter):
        mark.center.text = watermark_text

    def append_text(values: Sequence[str]) -> None:
        cells = []
        for value in values:
            cell = WriteOnlyCell(ws, value=_sanitize_excel_text(value))
            # 以等号开头的业务文本也必须按字面值保存。
            cell.data_type = "s"
            cells.append(cell)
        ws.append(cells)

    try:
        append_text((watermark_text,))
        append_text(headers)
        yield _XlsxWriter(append_text, wb, watermark_text)
    except BaseException:
        # openpyxl 只在压缩成功后清理只写工作表的临时文件。仅回收当前表，保留原始异常。
        writer = getattr(ws, "_writer", None)
        if writer is not None:
            try:
                if not ws.closed:
                    ws.close()
            except Exception as exc:
                logger.warning("导出工作表关闭失败", extra={"error_type": type(exc).__name__})
            try:
                if Path(writer.out).exists():
                    writer.cleanup()
            except OSError as exc:
                logger.warning("导出临时文件清理失败", extra={"error_type": type(exc).__name__})
        raise


def render_xlsx_bytes(
    *,
    sheet_title: str,
    watermark_text: str,
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
) -> bytes:
    """生成带工作表页眉页脚与首行水印信息的标准 .xlsx 二进制内容（供正式导出与审计导出共用）。"""
    with _watermarked_workbook(sheet_title=sheet_title, watermark_text=watermark_text, headers=headers) as writer:
        for row in rows:
            writer.append(row)
        return writer.finish()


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


async def _job_watermark(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    job: ExportJob,
    tenant_name: str,
    now: datetime,
) -> str:
    emp_name = (
        await tenant_session.execute(
            select(Employee.display_name).where(
                Employee.id == job.initiator_employee_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).scalar_one_or_none()
    acc_row = (
        await platform_session.execute(
            select(PlatformAccount.username, PlatformAccount.display_name).where(
                PlatformAccount.id == job.initiator_account_id
            )
        )
    ).one_or_none()
    if emp_name is None or acc_row is None:
        raise RuntimeError("导出发起人账号或员工资料不存在")
    username = str(acc_row[0])
    display_name = str(emp_name) if str(emp_name).strip() else str(acc_row[1])
    return build_watermark_text(
        exporter_display_name=display_name, exporter_username=username, tenant_name=tenant_name, exported_at=now
    )


async def _write_snapshot_batch(
    tenant_session: AsyncSession, job_id: UUID, batch: Sequence[ExportRowRecord], *, offset: int
) -> None:
    await tenant_session.execute(
        insert(ExportSnapshotRow),
        [
            {
                "export_job_id": job_id,
                "row_index": idx,
                "object_id": rec.object_id,
                "domain_id": rec.domain_id,
                "field_levels": {key: level.value for key, level in rec.field_levels.items()},
            }
            for idx, rec in enumerate(batch, start=offset)
        ],
    )


@dataclass(slots=True)
class _ExportCommitFileGuard:
    """绑定导出生成事务与落盘文件生命周期，区分提交前明确回滚与提交期结果不确定窗口。"""

    export_id: UUID
    file_id: UUID
    full_path: Path
    commit_attempted: bool = False
    _sync_session: Session | None = None
    _on_rollback: Callable[[Session], None] | None = None

    def detach(self) -> None:
        sync_sess = self._sync_session
        if sync_sess is None:
            return
        if self._on_rollback is not None and event.contains(sync_sess, "after_rollback", self._on_rollback):
            event.remove(sync_sess, "after_rollback", self._on_rollback)
        self._sync_session = None
        self._on_rollback = None


def _attach_export_file_guard(
    tenant_session: AsyncSession,
    *,
    export_id: UUID,
    file_id: UUID,
    full_path: Path,
) -> _ExportCommitFileGuard:
    sync_session = tenant_session.sync_session
    owner_transaction = sync_session.get_transaction()
    guard = _ExportCommitFileGuard(
        export_id=export_id,
        file_id=file_id,
        full_path=full_path,
        _sync_session=sync_session,
    )

    def _on_rollback(session: Session) -> None:
        if session.get_transaction() is not owner_transaction or session.in_nested_transaction():
            return
        # 仅在尚未发出 COMMIT 的确定性回滚路径下立即删盘；COMMIT 期间异常交由独立连接核验后再决定。
        # 不在 SQLAlchemy 事件回调内部调用 event.remove，避免迭代派发期间修改监听队列。
        if guard.commit_attempted:
            return
        try:
            full_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("导出回滚文件清理失败", extra={"error_type": type(exc).__name__})

    guard._on_rollback = _on_rollback
    event.listen(sync_session, "after_rollback", _on_rollback)
    return guard


async def _commit_export_with_file_guard(
    tenant_session: AsyncSession,
    guard: _ExportCommitFileGuard | None,
) -> None:
    """提交导出生成事务；若 COMMIT 期间断连或异常，按 PostgreSQL pg_xact_status 确认已中止后再删盘，未明则保守保留。"""
    if guard is None:
        await tenant_session.commit()
        return
    # 在发出 COMMIT 前取当前写事务编号（此时仍在提交前路径，若取号时即断连则由回滚钩子直接删盘）。
    raw_xid = await tenant_session.scalar(text("SELECT pg_current_xact_id()::text"))
    xid = str(raw_xid) if raw_xid is not None else None
    guard.commit_attempted = True
    try:
        await tenant_session.commit()
    except BaseException:
        guard.detach()
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
        xact_status: str | None = None
        verify_failed = False
        if xid is not None:
            try:
                bind = tenant_session.bind
                stmt = text("SELECT pg_xact_status(CAST(:xid AS xid8))")
                if isinstance(bind, AsyncEngine):
                    async with bind.connect() as verify_conn:
                        raw_status = await verify_conn.scalar(stmt, {"xid": xid})
                else:
                    raw_status = await tenant_session.scalar(stmt, {"xid": xid})
                    with contextlib.suppress(Exception):
                        await tenant_session.rollback()
                xact_status = str(raw_status) if raw_status is not None else None
            except Exception as verify_exc:
                verify_failed = True
                logger.warning(
                    "导出提交异常且复核事务状态失败，暂保留文件交由孤儿清理核对",
                    extra={
                        "export_id": str(guard.export_id),
                        "file_id": str(guard.file_id),
                        "error_type": type(verify_exc).__name__,
                    },
                )
        if xact_status == "aborted":
            try:
                guard.full_path.unlink(missing_ok=True)
            except OSError as unlink_exc:
                logger.warning(
                    "导出确认未提交后清理文件失败",
                    extra={
                        "export_id": str(guard.export_id),
                        "file_id": str(guard.file_id),
                        "error_type": type(unlink_exc).__name__,
                    },
                )
        elif xact_status == "committed":
            logger.warning(
                "导出提交期间客户端断连，但数据库已确认提交成功，保留导出文件",
                extra={"export_id": str(guard.export_id), "file_id": str(guard.file_id)},
            )
        elif not verify_failed:
            logger.warning(
                "导出提交事务状态未最终确定，保守保留导出文件交由孤儿清理核对",
                extra={
                    "export_id": str(guard.export_id),
                    "file_id": str(guard.file_id),
                    "xact_status": xact_status or "unknown",
                },
            )
        raise
    finally:
        guard.detach()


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
    on_progress: Callable[[int, int | None, str], Awaitable[None]] | None = None,
    expected_total_rows: int | None = None,
) -> _ExportCommitFileGuard | None:
    """同步与异步共用的唯一导出生成函数：以 fresh_ctx 逐批取数、写逐行授权快照、生成水印 .xlsx 并记录哈希与过期时间。"""
    actual_count = 0
    writer = None
    current_page = scope is ExportScope.CURRENT_PAGE
    batches = source.iter_eligible_batches(
        fresh_ctx, tenant_session, platform_session, query, scope=scope, batch_size=_EXPORT_BATCH_SIZE
    )
    # 批次由候选集推进。复核后即使整批为空，后续候选仍须正常读取。
    with contextlib.ExitStack() as files:
        async with contextlib.aclosing(batches):
            async for batch in batches:
                offset = actual_count
                count = offset + len(batch)
                if not current_page and count > async_max_rows:
                    raise AppError(
                        ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
                        _row_limit_reason(scope),
                        detail={"row_count": count, "limit": async_max_rows},
                    )
                if batch:
                    await _write_snapshot_batch(tenant_session, job.id, batch, offset=offset)
                    if writer is None:
                        watermark_text = await _job_watermark(
                            tenant_session, platform_session, job=job, tenant_name=fresh_ctx.tenant_name, now=now
                        )
                        writer = files.enter_context(
                            _watermarked_workbook(
                                sheet_title=source.default_file_stem,
                                watermark_text=watermark_text,
                                headers=[col.header for col in source.columns],
                            )
                        )
                    for record in batch:
                        writer.append(record.cells)
                    actual_count = count
                if on_progress is not None and (batch or current_page):
                    total = (expected_total_rows or count) if current_page else expected_total_rows
                    await on_progress(count, total, "正在读取导出数据")

        if writer is None:
            job.status = ExportJobStatus.EMPTY.value
            job.row_count = 0
            job.finished_at = now
            await tenant_session.flush()
            return None

        if on_progress is not None:
            await on_progress(actual_count, actual_count, "正在生成水印文件")

        xlsx_bytes = writer.finish()

    token = _CURRENT_EXPORT_TENANT_ID.set(fresh_ctx.tenant_id)
    try:
        retention_days = get_export_file_retention_days()
    finally:
        _CURRENT_EXPORT_TENANT_ID.reset(token)
    date_tag = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    display_name = f"{source.default_file_stem}_{date_tag}.xlsx"
    expires_at = now + timedelta(days=retention_days)

    stored_file, full_path = await files_service.store_generated(
        tenant_session,
        platform_session,
        tenant_id=fresh_ctx.tenant_id,
        category=FileCategory.EXPORT,
        owner_account_id=job.initiator_account_id,
        owner_employee_id=job.initiator_employee_id,
        filename=display_name,
        mime_type=XLSX_MEDIA_TYPE,
        data=xlsx_bytes,
        storage_root=storage_root,
        bound_object_type="export_job",
        bound_object_id=str(job.id),
        purge_after=expires_at,
        now=now,
    )

    # 文件刚落盘即绑定当前事务：提交前明确回滚立即删盘，提交期异常则先按库核验再决定。
    file_guard = _attach_export_file_guard(
        tenant_session,
        export_id=job.id,
        file_id=stored_file.id,
        full_path=full_path,
    )
    job.status = ExportJobStatus.READY.value
    job.row_count = actual_count
    job.file_id = stored_file.id
    job.file_name = display_name
    job.watermark_text = writer.watermark_text
    job.finished_at = now
    job.expires_at = expires_at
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
            "file_size": int(stored_file.size_bytes),
            "file_sha256": stored_file.sha256,
            "mode": mode,
        },
    )
    return file_guard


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
    ctx.require_human_account_id("服务账号不支持发起或下载个人正式导出文件")
    if scope is ExportScope.TENANT_ARCHIVE:
        raise AppError(
            ErrorCode.APPROVAL_REQUIRED,
            "全量归档导出属于高危操作，请经高危审批申请发起",
            detail={"action": "tenant_full_export"},
        )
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
            file_guard = await _generate_export_into_job(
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
            await _commit_export_with_file_guard(tenant_session, file_guard)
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
            meta=TaskCenterMeta(
                kind=source.task_kind,
                title=f"导出{source.default_file_stem}",
                initiator_account_id=fresh_ctx.account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                subject_type="export_job",
                subject_id=str(job.id),
                progress_total=eligible_count,
                stage_label="已排队，等待生成",
            ),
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
    actor_account_id = ctx.require_human_account_id("服务账号不支持发起或下载个人正式导出文件")
    job = (
        await tenant_session.execute(
            select(ExportJob).where(
                ExportJob.id == export_id,
                ExportJob.source_key == source_key,
            )
        )
    ).scalar_one_or_none()
    if job is None or job.initiator_account_id != actor_account_id:
        raise AppError(ErrorCode.NOT_FOUND, _EXPORT_NOT_FOUND_MESSAGE)
    return _to_export_job_response(job)


# 不注册为 AI 工具：手动重试异步导出任务需重新走发件箱与最新权限复核。
async def retry_export_job(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    source_key: str,
    export_id: UUID,
    clock: UtcClock = utc_now,
) -> ExportJobResponse:
    """手动重试失败且可重试的异步导出任务：严格按 P -> T 锁序复核权限与平台任务行锁，再更新租户任务与发件箱。"""
    ctx.require_human_account_id("服务账号不支持发起或下载个人正式导出文件")
    if tenant_session.in_transaction():
        raise RuntimeError("重试导出任务必须在租户库事务起点调用：禁止先持租户库锁再取平台库锁")
    source = get_export_data_source(source_key)
    try:
        # 预读业务操作标识并立即回滚释放租户库事务，确保后续严格按 P -> T 顺序加锁
        pre_row = (
            await tenant_session.execute(
                select(
                    ExportJob.initiator_account_id,
                    ExportJob.status,
                    ExportJob.business_op_id,
                ).where(
                    ExportJob.id == export_id,
                    ExportJob.source_key == source_key,
                )
            )
        ).one_or_none()
        await tenant_session.rollback()

        candidate_op_id: UUID | None = None
        if (
            pre_row is not None
            and pre_row[0] == ctx.account_id
            and pre_row[1] == ExportJobStatus.FAILED.value
            and pre_row[2] is not None
        ):
            candidate_op_id = pre_row[2]

        prepared_holder: list[PreparedTenantRetry] = []
        platform_retry_error: list[AppError] = []

        async def _lock_platform_dispatch(p_sess: AsyncSession) -> None:
            if candidate_op_id is None:
                return
            try:
                prepared_holder.append(
                    await prepare_tenant_task_retry(
                        p_sess,
                        tenant_id=ctx.tenant_id,
                        business_op_id=candidate_op_id,
                    )
                )
            except AppError as exc:
                platform_retry_error.append(exc)

        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=source.export_permission,
            clock=clock,
            before_tenant_db_lock=_lock_platform_dispatch,
        )
        fresh_ctx = guard_res.ctx

        job = (
            await tenant_session.execute(
                select(ExportJob)
                .where(
                    ExportJob.id == export_id,
                    ExportJob.source_key == source_key,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if job is None or job.initiator_account_id != fresh_ctx.account_id:
            raise AppError(ErrorCode.NOT_FOUND, _EXPORT_NOT_FOUND_MESSAGE)

        if job.status != ExportJobStatus.FAILED.value:
            raise AppError(
                ErrorCode.TASK_NOT_RETRYABLE,
                "仅失败状态的导出任务允许手动重试",
                detail={"status": job.status, "reason": "not_failed"},
            )
        if job.business_op_id is None:
            raise AppError(
                ErrorCode.TASK_NOT_RETRYABLE,
                "该导出任务不支持手动重试",
                detail={"status": job.status, "reason": "non_retryable"},
            )

        if platform_retry_error:
            raise platform_retry_error[0]
        if not prepared_holder or prepared_holder[0].business_op_id != job.business_op_id:
            raise AppError(
                ErrorCode.TASK_NOT_RETRYABLE,
                "导出任务状态刚刚发生变化，请刷新后重试",
                detail={"status": job.status, "reason": "state_changed"},
            )
        prepared = prepared_holder[0]

        job.status = ExportJobStatus.QUEUED.value
        job.error_message = None
        job.finished_at = None
        await tenant_session.flush()

        await enqueue_tenant_task(
            tenant_session,
            task=EXPORT_GENERATE_TASK_NAME,
            payload=ExportGeneratePayload(
                payload_version=1,
                tenant_id=fresh_ctx.tenant_id,
                export_id=job.id,
            ),
            business_op_id=job.business_op_id,
            meta=prepared.meta,
            run_no=prepared.next_run_no,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EXPORT_RETRIED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="export_job",
            target_id=job.id,
            detail={
                "export_id": str(job.id),
                "run_no": prepared.next_run_no,
                "source_key": job.source_key,
                "scope": job.scope,
            },
        )
        resp = _to_export_job_response(job)
        await tenant_session.commit()
        await platform_session.rollback()
        return resp
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：导出文件下载需经逐行实时授权复核并经文件模块统一下载出口返回。
async def download_export_file[Q](
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    source: ExportDataSource[Q],
    export_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode = FileDeliveryMode.DIRECT,
    clock: UtcClock = utc_now,
) -> Response:
    """按固定顺序执行下载对称复核：归属 -> ready -> 未过期 -> 实时批量逐行复核 -> 经 files.deliver 返回。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可下载个人导出文件")
    actor_account_id = ctx.require_human_account_id("服务账号不支持发起或下载个人正式导出文件")
    committed_denial = False
    try:
        job = (
            await tenant_session.execute(
                select(ExportJob)
                .where(
                    ExportJob.id == export_id,
                    ExportJob.source_key == source.source_key,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        # 1. 任务存在且发起人为当前账号、当前租户（否则 NOT_FOUND）
        if job is None or job.initiator_account_id != actor_account_id:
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

        # 3b. 全量归档导出一次性下载原子次数校验（行锁内校验）
        if job.max_downloads is not None and job.download_count >= job.max_downloads:
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.EXPORT_DOWNLOAD_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=ctx.account_id,
                actor_employee_id=ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason="already_downloaded",
                target_type="export_job",
                target_id=job.id,
                detail={
                    "source_key": job.source_key,
                    "scope": job.scope,
                    "reason": "already_downloaded",
                },
            )
            await tenant_session.commit()
            await platform_session.rollback()
            committed_denial = True
            raise AppError(
                ErrorCode.EXPORT_STALE,
                "该全量归档导出文件仅允许下载一次，已达到下载次数上限",
                detail={"reason": "already_downloaded"},
            )

        # 4. 以发起人当前授权（fresh=True）对快照逐行批量对称复核（单次批量 SQL 取当前对象状态，禁止逐行 SQL）
        fresh_ctx = await refresh_tenant_grants(
            ctx,
            tenant_session,
            platform_session=platform_session,
        )
        snapshot_rows = (
            await tenant_session.execute(
                select(ExportSnapshotRow.object_id, ExportSnapshotRow.field_levels)
                .where(ExportSnapshotRow.export_job_id == job.id)
                .order_by(ExportSnapshotRow.row_index.asc())
            )
        ).all()
        object_ids = [snap.object_id for snap in snapshot_rows]
        live_objects = await source.load_live_objects_by_ids(tenant_session, object_ids) if object_ids else {}

        stale_reason: str | None = None
        for snap in snapshot_rows:
            live_obj = live_objects.get(snap.object_id)
            if live_obj is None:
                stale_reason = "rows_changed"
                break
            cur_domain_id = live_obj.domain_id
            owner_emp_id = live_obj.owner_employee_id
            if not authorize_record(
                fresh_ctx,
                source.read_permission,
                domain_id=cur_domain_id,
                owner_employee_id=owner_emp_id,
            ) or not authorize_record(
                fresh_ctx,
                source.export_permission,
                domain_id=cur_domain_id,
                owner_employee_id=owner_emp_id,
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
                    owner_employee_id=owner_emp_id,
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

        # 5. 通过文件模块统一下载出口校验文件存在性、符号链接与 SHA-256 完整性，再写审计返回
        if job.file_id is None:
            logger.error("导出任务缺少关联文件记录", extra={"export_id": str(job.id), "tenant_id": str(ctx.tenant_id)})
            raise AppError(ErrorCode.INTERNAL_ERROR, "导出文件读取失败，请重新发起导出")

        stored_file = await files_service.get_stored_file_by_id(tenant_session, job.file_id)
        if stored_file is None:
            logger.error("导出关联文件记录不存在", extra={"export_id": str(job.id), "tenant_id": str(ctx.tenant_id)})
            raise AppError(ErrorCode.INTERNAL_ERROR, "导出文件读取失败，请重新发起导出")

        display_file_name = job.file_name or f"{source.default_file_stem}.xlsx"
        response = await files_service.deliver(
            stored_file,
            tenant_id=ctx.tenant_id,
            storage_root=storage_root,
            delivery_mode=delivery_mode,
            download_name=display_file_name,
            ascii_fallback_name=source.ascii_fallback_filename,
            verify_integrity=True,
        )

        # 6. 原子递增下载计数并写入下载成功审计并提交（deliver 校验已通过）
        try:
            job.download_count = int(job.download_count) + 1
            if job.first_downloaded_at is None:
                job.first_downloaded_at = now
            await tenant_session.flush()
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
        except BaseException:
            # 审计提交失败时关闭已打开的直出流句柄
            body_iter = getattr(response, "body_iterator", None)
            close_fn = getattr(body_iter, "close", None)
            if callable(close_fn):
                with contextlib.suppress(Exception):
                    close_fn()
            raise

        return response
    except BaseException:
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


async def reconcile_export_job(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    business_op_id: UUID,
) -> bool | None:
    """仅由 worker 回收失联或已终结的作业，不注册为 AI 工具。调用方已锁定平台派发记录。"""
    job = await tenant_session.scalar(
        select(ExportJob).where(ExportJob.business_op_id == business_op_id).with_for_update(skip_locked=True)
    )
    if job is None:
        exists = await tenant_session.scalar(select(ExportJob.id).where(ExportJob.business_op_id == business_op_id))
        if exists is not None:
            # 生成事务仍持行锁时不能抢占或覆盖它。
            return None
        logger.error(
            "导出对账未找到对应的租户导出作业记录",
            extra={"tenant_id": str(tenant_id), "business_op_id": str(business_op_id)},
        )
        raise RuntimeError("导出对账缺少对应的租户导出作业记录")
    if job.status in (ExportJobStatus.READY.value, ExportJobStatus.EMPTY.value):
        await mark_succeeded(
            platform_session,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            progress_done=job.row_count,
            progress_total=job.row_count,
            stage_label="导出已完成",
            tenant_session=tenant_session,
        )
        return True

    if job.status in (ExportJobStatus.RUNNING.value, ExportJobStatus.QUEUED.value):
        job.status = ExportJobStatus.FAILED.value
        job.error_message = SAFE_TECHNICAL_FAILURE_MESSAGE
        job.finished_at = utc_now()
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.EXPORT_FAILED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=job.initiator_account_id,
            actor_employee_id=job.initiator_employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="export_job",
            target_id=job.id,
            detail={"source_key": job.source_key, "scope": job.scope, "reason": "worker_interrupted"},
        )
    if job.status != ExportJobStatus.FAILED.value or not job.error_message:
        raise RuntimeError("导出任务终态或失败原因无效")
    await mark_failed(
        platform_session,
        tenant_id=tenant_id,
        business_op_id=business_op_id,
        error_message=job.error_message,
        retryable=job.error_message == SAFE_TECHNICAL_FAILURE_MESSAGE,
        tenant_session=tenant_session,
    )
    return False


# 不注册为 AI 工具：供 Procrastinate 异步任务薄封装调用的后台导出执行函数。
async def execute_export_generate_task(
    *,
    platform_session_factory: async_sessionmaker[AsyncSession],
    payload: ExportGeneratePayload,
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> bool:
    """执行异步导出，重复消费只接续未完成的生成任务，实时重算发起人授权。"""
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

        # 阶段 1：首次领取提交可见进度。重复消费由阶段 2 的行锁和状态复查保证只生成一次。
        job = (
            await tenant_session.execute(
                select(ExportJob)
                .where(ExportJob.id == payload.export_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if job is None or job.status not in (ExportJobStatus.QUEUED.value, ExportJobStatus.RUNNING.value):
            await tenant_session.rollback()
            return False

        if job.status == ExportJobStatus.QUEUED.value:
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
                business_op_id = job.business_op_id
                await tenant_session.commit()
                await platform_session.rollback()
                if business_op_id is not None:
                    async with platform_session_factory() as tc_sess, tc_sess.begin():
                        await mark_failed(
                            tc_sess,
                            tenant_id=payload.tenant_id,
                            business_op_id=business_op_id,
                            error_message=_EXPORT_PERM_CHANGED_REASON_CN,
                            retryable=False,
                        )
                return False

            parsed_query = source.parse_query(job.normalized_query)
            scope = ExportScope(job.scope)
            token = _CURRENT_EXPORT_TENANT_ID.set(fresh_ctx.tenant_id)
            try:
                async_max = (
                    get_export_archive_max_rows()
                    if scope is ExportScope.TENANT_ARCHIVE
                    else get_export_async_max_rows()
                )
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
                job.error_message = _row_limit_reason(scope)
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
                business_op_id = job.business_op_id
                await tenant_session.commit()
                await platform_session.rollback()
                if business_op_id is not None:
                    async with platform_session_factory() as tc_sess, tc_sess.begin():
                        await mark_failed(
                            tc_sess,
                            tenant_id=payload.tenant_id,
                            business_op_id=business_op_id,
                            error_message=_row_limit_reason(scope),
                            retryable=False,
                        )
                return False

            business_op_id = job.business_op_id

            async def _on_export_progress(done: int, total: int | None, stage: str) -> None:
                if business_op_id is None:
                    return
                async with platform_session_factory() as tc_sess, tc_sess.begin():
                    await report_progress(
                        tc_sess,
                        tenant_id=payload.tenant_id,
                        business_op_id=business_op_id,
                        done=done,
                        total=total,
                        stage_label=stage,
                    )

            if business_op_id is not None:
                async with platform_session_factory() as tc_sess, tc_sess.begin():
                    await report_progress(
                        tc_sess,
                        tenant_id=payload.tenant_id,
                        business_op_id=business_op_id,
                        done=0,
                        total=live_count,
                        stage_label="正在查询导出数据",
                        force=True,
                    )

            file_guard: _ExportCommitFileGuard | None = None
            try:
                file_guard = await _generate_export_into_job(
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
                    on_progress=_on_export_progress,
                    expected_total_rows=live_count,
                )
            except AppError as exc:
                if exc.code in {ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED, ErrorCode.PLAN_LIMIT_EXCEEDED}:
                    is_quota = exc.code is ErrorCode.PLAN_LIMIT_EXCEEDED
                    reason_cn = _EXPORT_QUOTA_EXCEEDED_REASON_CN if is_quota else _row_limit_reason(scope)
                    await tenant_session.rollback()
                    await platform_session.rollback()
                    reloaded = await tenant_session.get(ExportJob, payload.export_id)
                    if reloaded is not None:
                        reloaded.status = ExportJobStatus.FAILED.value
                        reloaded.error_message = reason_cn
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
                                "reason": "storage_quota_exceeded" if is_quota else "row_limit_exceeded",
                            },
                        )
                        await tenant_session.commit()
                    if business_op_id is not None:
                        async with platform_session_factory() as tc_sess, tc_sess.begin():
                            await mark_failed(
                                tc_sess,
                                tenant_id=payload.tenant_id,
                                business_op_id=business_op_id,
                                error_message=reason_cn,
                                retryable=False,
                            )
                    return False
                raise
            except Exception:
                # 技术性故障（数据库/磁盘/未预期异常）：统一安全中文提示且允许手动重试（绝不外泄异常原文）
                await _rollback_sessions(tenant_session, platform_session)
                reloaded = await tenant_session.get(ExportJob, payload.export_id)
                if reloaded is not None:
                    reloaded.status = ExportJobStatus.FAILED.value
                    reloaded.error_message = SAFE_TECHNICAL_FAILURE_MESSAGE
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
                            "reason": "technical_error",
                        },
                    )
                    await tenant_session.commit()
                if business_op_id is not None:
                    async with platform_session_factory() as tc_sess, tc_sess.begin():
                        await mark_failed(
                            tc_sess,
                            tenant_id=payload.tenant_id,
                            business_op_id=business_op_id,
                            error_message=SAFE_TECHNICAL_FAILURE_MESSAGE,
                            retryable=True,
                        )
                return False

            final_count = job.row_count
            await _commit_export_with_file_guard(tenant_session, file_guard)
            await platform_session.rollback()
            if business_op_id is not None:
                async with platform_session_factory() as tc_sess, tc_sess.begin():
                    await mark_succeeded(
                        tc_sess,
                        tenant_id=payload.tenant_id,
                        business_op_id=business_op_id,
                        stage_label="导出已完成",
                        progress_done=final_count,
                        progress_total=final_count,
                    )
            return True
        except BaseException:
            await _rollback_sessions(tenant_session, platform_session)
            raise


# 不注册为 AI 工具：高危审批“租户全量归档导出”执行器，仅由 approvals.service 在审批通过后调用。
async def create_archive_export(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    tenant_code: str,
    tenant_name: str,
    plan_permissions: frozenset[str],
    initiator_account_id: UUID,
    initiator_employee_id: UUID,
    source_key: str,
    approval_id: UUID,
    now: datetime,
) -> dict[str, object]:
    """按发起人 fresh=True 授权建立 tenant_archive 异步全量导出（按 approval_id 幂等，一次性下载 max_downloads=1）。"""
    existing = (
        await tenant_session.execute(select(ExportJob).where(ExportJob.approval_id == approval_id))
    ).scalar_one_or_none()
    if existing is not None:
        return {"export_id": str(existing.id), "status": existing.status, "idempotent": True}

    source = get_export_data_source(source_key)

    initiator_emp = (
        await tenant_session.execute(
            select(Employee).where(
                Employee.id == initiator_employee_id,
                Employee.employee_type == EmployeeType.MEMBER,
            )
        )
    ).scalar_one_or_none()
    if initiator_emp is None:
        raise AppError(ErrorCode.NOT_FOUND, "全量导出发起人已非本租户成员，无法执行导出")

    initiator_mem = (
        await platform_session.execute(
            select(TenantMembership.status)
            .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id == initiator_account_id,
                TenantMembership.status == TenantMembershipStatus.ACTIVE,
                PlatformAccount.status == PlatformAccountStatus.ACTIVE,
            )
        )
    ).scalar_one_or_none()
    if initiator_mem is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "全量导出发起人成员关系或账号当前不可用")

    fresh_grants = await load_tenant_grants(
        tenant_session,
        tenant_id=tenant_id,
        employee_id=initiator_employee_id,
        plan_permissions=plan_permissions,
        fresh=True,
        now=now,
        platform_session=platform_session,
    )
    fresh_ctx = TenantContext(
        tenant_id=tenant_id,
        tenant_code=tenant_code,
        tenant_name=tenant_name,
        account_id=initiator_account_id,
        employee_id=initiator_employee_id,
        session_id=None,
        session_version=0,
        plan_permissions=plan_permissions,
        request_id=None,
        grants=fresh_grants,
    )

    if not await source.has_any_export_domain(fresh_ctx, tenant_session):
        raise AppError(ErrorCode.PERMISSION_DENIED, _NO_EXPORT_DOMAIN_MESSAGE)

    parsed_query = source.parse_query({})
    normalized = source.normalize_query(parsed_query)
    normalized_json = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    token = _CURRENT_EXPORT_TENANT_ID.set(tenant_id)
    try:
        archive_max = get_export_archive_max_rows(tenant_id)
    finally:
        _CURRENT_EXPORT_TENANT_ID.reset(token)

    eligible_count = await source.count_eligible_rows(
        fresh_ctx,
        tenant_session,
        platform_session,
        parsed_query,
        scope=ExportScope.TENANT_ARCHIVE,
    )
    if eligible_count > archive_max:
        raise AppError(
            ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
            f"全量归档导出记录共 {eligible_count} 行，超过全量归档上限 {archive_max} 行",
            detail={"row_count": eligible_count, "limit": archive_max},
        )

    export_id = uuid4()
    business_op_id = uuid4()
    job = ExportJob(
        id=export_id,
        source_key=source.source_key,
        scope=ExportScope.TENANT_ARCHIVE.value,
        normalized_query=normalized,
        initiator_account_id=initiator_account_id,
        initiator_employee_id=initiator_employee_id,
        status=ExportJobStatus.QUEUED.value,
        row_count=eligible_count,
        business_op_id=business_op_id,
        approval_id=approval_id,
        max_downloads=1,
        download_count=0,
        created_at=now,
    )
    tenant_session.add(job)
    await tenant_session.flush()

    await enqueue_tenant_task(
        tenant_session,
        task=EXPORT_GENERATE_TASK_NAME,
        payload=ExportGeneratePayload(
            payload_version=1,
            tenant_id=tenant_id,
            export_id=job.id,
        ),
        business_op_id=business_op_id,
        meta=TaskCenterMeta(
            kind=source.task_kind,
            title=f"全量归档导出{source.default_file_stem}",
            initiator_account_id=initiator_account_id,
            initiator_employee_id=initiator_employee_id,
            subject_type="export_job",
            subject_id=str(job.id),
            progress_total=eligible_count,
            stage_label="已批准并排队，等待生成全量归档文件",
        ),
    )
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.EXPORT_CREATED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=initiator_account_id,
        actor_employee_id=initiator_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="export_job",
        target_id=job.id,
        detail={
            "source_key": source.source_key,
            "scope": ExportScope.TENANT_ARCHIVE.value,
            "normalized_query": normalized_json,
            "row_count": eligible_count,
            "mode": "async",
        },
    )
    return {"export_id": str(job.id), "status": job.status, "row_count": eligible_count}


__all__ = [
    "ExportColumnSpec",
    "ExportDataSource",
    "ExportObjectLiveState",
    "ExportRowRecord",
    "build_watermark_text",
    "create_archive_export",
    "create_export",
    "download_export_file",
    "execute_export_generate_task",
    "format_export_datetime",
    "get_export_archive_max_rows",
    "get_export_async_max_rows",
    "get_export_data_source",
    "get_export_file_retention_days",
    "get_export_job",
    "get_export_sync_max_rows",
    "reconcile_export_job",
    "register_export_data_source",
    "render_xlsx_bytes",
    "retry_export_job",
]
