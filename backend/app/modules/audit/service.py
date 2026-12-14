"""审计查询与带水印同步导出服务（#100 / #103：读时白名单复核、脱敏、先审计提交再流式返回）。

不注册为 AI 工具：审计日志查询、导出与留存清理严禁开放给 AI 智能体调用。
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import quote
from uuid import UUID

from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.auth.authorization import TenantContext
from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.tenant_audit import (
    TENANT_AUDIT_DETAIL_WHITELIST,
    TenantAuditAction,
    get_tenant_audit_action_category,
    write_tenant_audit,
)
from app.core.config_registry import (
    AUDIT_EXPORT_MAX_ROWS_KEY,
    DEFAULT_AUDIT_EXPORT_MAX_ROWS,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.audit_partitioning import SHANGHAI_TZ
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import (
    AUDIT_DETAIL_WHITELIST,
    AuditAction,
    AuditActorType,
    AuditOutcome,
    PlatformAuditLog,
    record_platform_audit,
)
from app.db.tenant.audit import (
    TenantAuditActorType,
    TenantAuditCategory,
    TenantAuditEvent,
    TenantAuditOutcome,
)
from app.db.tenant.employees import Employee
from app.modules.audit.catalog import (
    PLATFORM_ACTION_LABELS,
    TENANT_ACTION_LABELS,
    format_audit_detail,
    get_platform_action_label,
    get_tenant_action_label,
)
from app.modules.audit.retention import (
    PlatformRetentionResult,
    TenantFanoutResult,
    TenantRetentionResult,
    compute_effective_audit_cutoff,
    fanout_tenant_retention,
    run_platform_audit_retention,
    run_retention_cli,
    run_tenant_retention_sweep,
)
from app.modules.audit.schemas import (
    AUDIT_PLATFORM_RETENTION_TASK_NAME,
    RETENTION_TENANT_FANOUT_TASK_NAME,
    RETENTION_TENANT_SWEEP_TASK_NAME,
    AuditDetailItem,
    ExportPlatformAuditLogsRequest,
    ExportTenantAuditEventsRequest,
    PeriodicRetentionPayload,
    PlatformAuditActionItem,
    PlatformAuditActionListResponse,
    PlatformAuditActor,
    PlatformAuditLogItem,
    PlatformAuditLogListResponse,
    TenantAuditActionItem,
    TenantAuditActionListResponse,
    TenantAuditActor,
    TenantAuditEventItem,
    TenantAuditEventListResponse,
    TenantRetentionSweepPayload,
)
from app.modules.exports import service as exports_service
from app.modules.exports.schemas import XLSX_MEDIA_TYPE

MAX_AUDIT_QUERY_SPAN_DAYS: Final[int] = 366
_MAX_AUDIT_QUERY_SPAN: Final[timedelta] = timedelta(days=MAX_AUDIT_QUERY_SPAN_DAYS)

_OUTCOME_LABELS: Final[dict[str, str]] = {"allowed": "成功", "denied": "拒绝"}
_CATEGORY_LABELS: Final[dict[str, str]] = {
    "operation": "操作审计",
    "authorization": "授权审计",
    "data_access": "数据访问审计",
}


def _get_audit_export_max_rows(*, tenant_id: UUID | None = None) -> int:
    raw = (
        get_config_value(AUDIT_EXPORT_MAX_ROWS_KEY)
        if tenant_id is None
        else get_tenant_config_value(AUDIT_EXPORT_MAX_ROWS_KEY, tenant_id)
    )
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return DEFAULT_AUDIT_EXPORT_MAX_ROWS
    return raw


def _validate_audit_time_range(
    occurred_from: datetime,
    occurred_to: datetime,
    *,
    location_prefix: str = "query",
) -> tuple[datetime, datetime]:
    if occurred_from.tzinfo is None or occurred_to.tzinfo is None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "查询起止时间必须包含时区信息",
            detail={
                "fields": [
                    {
                        "loc": [location_prefix, "occurred_from"],
                        "code": "invalid_time_range",
                        "message": "查询起止时间必须包含时区信息",
                    }
                ]
            },
        )
    start_utc = occurred_from.astimezone(UTC)
    end_utc = occurred_to.astimezone(UTC)
    if start_utc > end_utc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "起始时间不能晚于截止时间",
            detail={
                "fields": [
                    {
                        "loc": [location_prefix, "occurred_from"],
                        "code": "invalid_time_range",
                        "message": "起始时间不能晚于截止时间",
                    }
                ]
            },
        )
    if (end_utc - start_utc) > _MAX_AUDIT_QUERY_SPAN:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"审计查询时间跨度不能超过 {MAX_AUDIT_QUERY_SPAN_DAYS} 天",
            detail={
                "fields": [
                    {
                        "loc": [location_prefix, "occurred_to"],
                        "code": "audit_range_too_wide",
                        "message": f"审计查询时间跨度不能超过 {MAX_AUDIT_QUERY_SPAN_DAYS} 天",
                    }
                ]
            },
        )
    return start_utc, end_utc


def _build_xlsx_download_headers(download_name: str, ascii_fallback: str) -> dict[str, str]:
    encoded = quote(download_name, safe="")
    return {
        "Content-Disposition": f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }


def _format_detail_for_xlsx(items: Sequence[AuditDetailItem]) -> str:
    if not items:
        return ""
    return "；".join(f"{item.label}：{'' if item.value is None else item.value}" for item in items)


def _format_ts_shanghai(dt: datetime) -> str:
    return exports_service.format_export_datetime(dt)


# ---------------------------------------------------------------------------
# 平台审计查询、动作目录与带水印导出
# ---------------------------------------------------------------------------


def list_platform_audit_actions() -> PlatformAuditActionListResponse:
    items = [
        PlatformAuditActionItem(action=action.value, label=label)
        for action, label in sorted(PLATFORM_ACTION_LABELS.items(), key=lambda pair: pair[0].value)
    ]
    return PlatformAuditActionListResponse(items=items)


def _platform_allowed_detail_keys(action: str) -> frozenset[str]:
    try:
        return AUDIT_DETAIL_WHITELIST[AuditAction(action)]
    except ValueError, KeyError:
        return frozenset()


async def _load_platform_accounts_map(
    platform_session: AsyncSession,
    account_ids: set[UUID],
) -> dict[UUID, tuple[str, str]]:
    if not account_ids:
        return {}
    rows = (
        await platform_session.execute(
            select(PlatformAccount.id, PlatformAccount.username, PlatformAccount.display_name).where(
                PlatformAccount.id.in_(sorted(account_ids))
            )
        )
    ).all()
    return {aid: (str(uname), str(dname)) for aid, uname, dname in rows}


def _build_platform_audit_filters(
    *,
    start_utc: datetime,
    end_utc: datetime,
    action: str | None,
    actor_type: AuditActorType | None,
    actor_account_id: UUID | None,
    target_type: str | None,
    target_id: str | None,
    outcome: AuditOutcome | None,
    request_id: str | None,
) -> list[ColumnElement[bool]]:
    conds: list[ColumnElement[bool]] = [
        PlatformAuditLog.occurred_at >= start_utc,
        PlatformAuditLog.occurred_at <= end_utc,
    ]
    if action:
        conds.append(PlatformAuditLog.action == action.strip())
    if actor_type is not None:
        conds.append(PlatformAuditLog.actor_type == actor_type)
    if actor_account_id is not None:
        conds.append(PlatformAuditLog.actor_account_id == actor_account_id)
    if target_type:
        conds.append(PlatformAuditLog.target_type == target_type.strip())
    if target_id:
        conds.append(PlatformAuditLog.target_id == target_id.strip())
    if outcome is not None:
        conds.append(PlatformAuditLog.outcome == outcome)
    if request_id:
        conds.append(PlatformAuditLog.request_id == request_id.strip())
    return conds


def _serialize_platform_audit_row(
    row: PlatformAuditLog,
    accounts_map: dict[UUID, tuple[str, str]],
) -> PlatformAuditLogItem:
    actor: PlatformAuditActor | None = None
    if row.actor_account_id is not None:
        uname, dname = accounts_map.get(row.actor_account_id, ("未知账号", "未知用户"))
        actor = PlatformAuditActor(account_id=row.actor_account_id, username=uname, display_name=dname)

    formatted_details = [
        AuditDetailItem(key=item.key, label=item.label, value=item.value)
        for item in format_audit_detail(row.detail, allowed_keys=_platform_allowed_detail_keys(row.action))
    ]
    return PlatformAuditLogItem(
        id=row.id,
        occurred_at=row.occurred_at,
        actor_type=row.actor_type,
        actor=actor,
        actor_description=row.actor_description,
        action=row.action,
        action_label=get_platform_action_label(row.action),
        target_type=row.target_type,
        target_id=row.target_id,
        outcome=row.outcome,
        denied_reason=row.denied_reason,
        reason=row.reason,
        request_id=row.request_id,
        client_ip=row.client_ip,
        detail=formatted_details,
    )


async def list_platform_audit_logs(
    platform_session: AsyncSession,
    *,
    occurred_from: datetime,
    occurred_to: datetime,
    action: str | None = None,
    actor_type: AuditActorType | None = None,
    actor_account_id: UUID | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: AuditOutcome | None = None,
    request_id: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> PlatformAuditLogListResponse:
    start_utc, end_utc = _validate_audit_time_range(occurred_from, occurred_to, location_prefix="query")
    effective_page_size = clamp_page_size(page_size)
    conds = _build_platform_audit_filters(
        start_utc=start_utc,
        end_utc=end_utc,
        action=action,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        request_id=request_id,
    )

    total = int(
        (await platform_session.execute(select(func.count(PlatformAuditLog.id)).where(*conds))).scalar_one()  # type: ignore[arg-type]
    )
    if total == 0:
        return PlatformAuditLogListResponse(items=[], total=0, page=page, page_size=effective_page_size)

    offset = (page - 1) * effective_page_size
    rows = list(
        (
            await platform_session.execute(
                select(PlatformAuditLog)
                .where(*conds)  # type: ignore[arg-type]
                .order_by(PlatformAuditLog.occurred_at.desc(), PlatformAuditLog.id.desc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    account_ids = {r.actor_account_id for r in rows if r.actor_account_id is not None}
    accounts_map = await _load_platform_accounts_map(platform_session, account_ids)
    items = [_serialize_platform_audit_row(row, accounts_map) for row in rows]
    return PlatformAuditLogListResponse(items=items, total=total, page=page, page_size=effective_page_size)


async def export_platform_audit_logs(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    payload: ExportPlatformAuditLogsRequest,
    clock: UtcClock = utc_now,
) -> Response:
    """同步导出带水印平台审计 Excel：超限拒导，先提交 platform_audit.exported 审计再流式返回。"""
    start_utc, end_utc = _validate_audit_time_range(payload.occurred_from, payload.occurred_to, location_prefix="body")
    conds = _build_platform_audit_filters(
        start_utc=start_utc,
        end_utc=end_utc,
        action=payload.action,
        actor_type=payload.actor_type,
        actor_account_id=payload.actor_account_id,
        target_type=payload.target_type,
        target_id=payload.target_id,
        outcome=payload.outcome,
        request_id=payload.request_id,
    )
    max_rows = _get_audit_export_max_rows(tenant_id=None)
    total = int(
        (await platform_session.execute(select(func.count(PlatformAuditLog.id)).where(*conds))).scalar_one()  # type: ignore[arg-type]
    )
    if total > max_rows:
        raise AppError(
            ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
            f"符合条件的审计记录共 {total} 行，超过单次导出上限 {max_rows} 行，请缩小筛选范围后重试",
            detail={"row_count": total, "limit": max_rows},
        )

    rows = list(
        (
            await platform_session.execute(
                select(PlatformAuditLog)
                .where(*conds)  # type: ignore[arg-type]
                .order_by(PlatformAuditLog.occurred_at.desc(), PlatformAuditLog.id.desc())
            )
        )
        .scalars()
        .all()
    )
    account_ids = {r.actor_account_id for r in rows if r.actor_account_id is not None}
    accounts_map = await _load_platform_accounts_map(platform_session, account_ids)
    items = [_serialize_platform_audit_row(row, accounts_map) for row in rows]

    now = read_clock(clock)
    watermark = exports_service.build_watermark_text(
        exporter_display_name=auth_session.display_name,
        exporter_username=auth_session.username,
        tenant_name="平台",
        exported_at=now,
    )
    headers = [
        "发生时间",
        "执行者类型",
        "执行者",
        "操作动作",
        "目标类型",
        "目标编号",
        "结果",
        "拒绝原因",
        "原因说明",
        "请求编号",
        "客户端 IP",
        "明细",
    ]
    sheet_rows = [
        [
            _format_ts_shanghai(it.occurred_at),
            it.actor_type.value,
            (
                f"{it.actor.display_name}（{it.actor.username}）"
                if it.actor is not None
                else (it.actor_description or it.actor_type.value)
            ),
            it.action_label,
            it.target_type,
            it.target_id or "",
            _OUTCOME_LABELS.get(it.outcome.value, it.outcome.value),
            it.denied_reason or "",
            it.reason or "",
            it.request_id or "",
            it.client_ip or "",
            _format_detail_for_xlsx(it.detail),
        ]
        for it in items
    ]
    xlsx_bytes = exports_service.render_xlsx_bytes(
        sheet_title="平台审计日志",
        watermark_text=watermark,
        headers=headers,
        rows=sheet_rows,
    )

    # 先写并提交平台审计再返回文件；审计写入失败则抛出异常、绝不返回文件
    await record_platform_audit(
        platform_session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.PLATFORM_AUDIT_EXPORTED,
        target_type="platform_audit_logs",
        target_id="export",
        outcome=AuditOutcome.ALLOWED,
        detail={
            "occurred_from": start_utc.isoformat(),
            "occurred_to": end_utc.isoformat(),
            "action_filter": payload.action,
            "actor_type_filter": payload.actor_type.value if payload.actor_type is not None else None,
            "outcome_filter": payload.outcome.value if payload.outcome is not None else None,
            "row_count": len(items),
        },
    )
    await platform_session.commit()

    date_tag = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    return Response(
        content=xlsx_bytes,
        status_code=200,
        media_type=XLSX_MEDIA_TYPE,
        headers=_build_xlsx_download_headers(f"平台审计日志_{date_tag}.xlsx", f"platform_audit_{date_tag}.xlsx"),
    )


# ---------------------------------------------------------------------------
# 租户审计查询、动作目录与带水印导出
# ---------------------------------------------------------------------------


def list_tenant_audit_actions(*, category: TenantAuditCategory | None = None) -> TenantAuditActionListResponse:
    items: list[TenantAuditActionItem] = []
    for action, label in sorted(TENANT_ACTION_LABELS.items(), key=lambda pair: pair[0].value):
        cat = get_tenant_audit_action_category(action)
        if category is not None and cat is not category:
            continue
        items.append(TenantAuditActionItem(action=action.value, label=label, category=cat))
    return TenantAuditActionListResponse(items=items)


def _tenant_allowed_detail_keys(action: str) -> frozenset[str]:
    try:
        return TENANT_AUDIT_DETAIL_WHITELIST[TenantAuditAction(action)]
    except ValueError, KeyError:
        return frozenset()


def _build_tenant_audit_filters(
    *,
    start_utc: datetime,
    end_utc: datetime,
    category: TenantAuditCategory | None,
    action: str | None,
    actor_type: TenantAuditActorType | None,
    actor_employee_id: UUID | None,
    target_type: str | None,
    target_id: str | None,
    outcome: TenantAuditOutcome | None,
    request_id: str | None,
) -> list[ColumnElement[bool]]:
    conds: list[ColumnElement[bool]] = [
        TenantAuditEvent.occurred_at >= start_utc,
        TenantAuditEvent.occurred_at <= end_utc,
    ]
    if category is not None:
        conds.append(TenantAuditEvent.category == category.value)
    if action:
        conds.append(TenantAuditEvent.action == action.strip())
    if actor_type is not None:
        conds.append(TenantAuditEvent.actor_type == actor_type.value)
    if actor_employee_id is not None:
        conds.append(TenantAuditEvent.actor_employee_id == actor_employee_id)
    if target_type:
        conds.append(TenantAuditEvent.target_type == target_type.strip())
    if target_id:
        conds.append(TenantAuditEvent.target_id == target_id.strip())
    if outcome is not None:
        conds.append(TenantAuditEvent.outcome == outcome.value)
    if request_id:
        conds.append(TenantAuditEvent.request_id == request_id.strip())
    return conds


async def _load_tenant_employees_map(
    tenant_session: AsyncSession,
    employee_ids: set[UUID],
) -> dict[UUID, tuple[str, str]]:
    if not employee_ids:
        return {}
    rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.display_name, Employee.employee_no).where(
                Employee.id.in_(sorted(employee_ids))
            )
        )
    ).all()
    return {eid: (str(dname), str(eno)) for eid, dname, eno in rows}


def _serialize_tenant_audit_row(
    row: TenantAuditEvent,
    *,
    employees_map: dict[UUID, tuple[str, str]],
    accounts_map: dict[UUID, tuple[str, str]],
) -> TenantAuditEventItem:
    actor: TenantAuditActor | None = None
    actor_desc: str | None = None
    if row.actor_type == TenantAuditActorType.SYSTEM.value:
        actor_desc = "系统"
    else:
        emp_name, emp_no = (
            employees_map.get(row.actor_employee_id, (None, None)) if row.actor_employee_id else (None, None)
        )
        uname, acc_dname = (
            accounts_map.get(row.actor_account_id, (None, None)) if row.actor_account_id else (None, None)
        )
        actor = TenantAuditActor(
            account_id=row.actor_account_id,
            employee_id=row.actor_employee_id,
            username=uname,
            display_name=emp_name or acc_dname,
            employee_no=emp_no,
        )

    formatted_details = [
        AuditDetailItem(key=item.key, label=item.label, value=item.value)
        for item in format_audit_detail(row.detail, allowed_keys=_tenant_allowed_detail_keys(row.action))
    ]
    return TenantAuditEventItem(
        id=row.id,
        occurred_at=row.occurred_at,
        category=TenantAuditCategory(row.category),
        actor_type=TenantAuditActorType(row.actor_type),
        actor=actor,
        actor_description=actor_desc,
        action=row.action,
        action_label=get_tenant_action_label(row.action),
        target_type=row.target_type,
        target_id=row.target_id,
        outcome=TenantAuditOutcome(row.outcome),
        denied_reason=row.denied_reason,
        request_id=row.request_id,
        detail=formatted_details,
    )


async def list_tenant_audit_events(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    occurred_from: datetime,
    occurred_to: datetime,
    category: TenantAuditCategory | None = None,
    action: str | None = None,
    actor_type: TenantAuditActorType | None = None,
    actor_employee_id: UUID | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: TenantAuditOutcome | None = None,
    request_id: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> TenantAuditEventListResponse:
    start_utc, end_utc = _validate_audit_time_range(occurred_from, occurred_to, location_prefix="query")
    effective_page_size = clamp_page_size(page_size)
    conds = _build_tenant_audit_filters(
        start_utc=start_utc,
        end_utc=end_utc,
        category=category,
        action=action,
        actor_type=actor_type,
        actor_employee_id=actor_employee_id,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        request_id=request_id,
    )

    total = int(
        (await tenant_session.execute(select(func.count(TenantAuditEvent.id)).where(*conds))).scalar_one()  # type: ignore[arg-type]
    )
    if total == 0:
        return TenantAuditEventListResponse(items=[], total=0, page=page, page_size=effective_page_size)

    offset = (page - 1) * effective_page_size
    rows = list(
        (
            await tenant_session.execute(
                select(TenantAuditEvent)
                .where(*conds)  # type: ignore[arg-type]
                .order_by(TenantAuditEvent.occurred_at.desc(), TenantAuditEvent.id.desc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    emp_ids = {r.actor_employee_id for r in rows if r.actor_employee_id is not None}
    acc_ids = {r.actor_account_id for r in rows if r.actor_account_id is not None}
    employees_map = await _load_tenant_employees_map(tenant_session, emp_ids)
    accounts_map = await _load_platform_accounts_map(platform_session, acc_ids)
    items = [_serialize_tenant_audit_row(row, employees_map=employees_map, accounts_map=accounts_map) for row in rows]
    return TenantAuditEventListResponse(items=items, total=total, page=page, page_size=effective_page_size)


async def export_tenant_audit_events(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: ExportTenantAuditEventsRequest,
    clock: UtcClock = utc_now,
) -> Response:
    """同步导出带水印租户审计 Excel：超限拒导，先提交 data_access 审计 audit.exported 再流式返回。"""
    start_utc, end_utc = _validate_audit_time_range(payload.occurred_from, payload.occurred_to, location_prefix="body")
    conds = _build_tenant_audit_filters(
        start_utc=start_utc,
        end_utc=end_utc,
        category=payload.category,
        action=payload.action,
        actor_type=payload.actor_type,
        actor_employee_id=payload.actor_employee_id,
        target_type=payload.target_type,
        target_id=payload.target_id,
        outcome=payload.outcome,
        request_id=payload.request_id,
    )
    max_rows = _get_audit_export_max_rows(tenant_id=ctx.tenant_id)
    total = int(
        (await tenant_session.execute(select(func.count(TenantAuditEvent.id)).where(*conds))).scalar_one()  # type: ignore[arg-type]
    )
    if total > max_rows:
        raise AppError(
            ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
            f"符合条件的审计记录共 {total} 行，超过单次导出上限 {max_rows} 行，请缩小筛选范围后重试",
            detail={"row_count": total, "limit": max_rows},
        )

    rows = list(
        (
            await tenant_session.execute(
                select(TenantAuditEvent)
                .where(*conds)  # type: ignore[arg-type]
                .order_by(TenantAuditEvent.occurred_at.desc(), TenantAuditEvent.id.desc())
            )
        )
        .scalars()
        .all()
    )
    emp_ids = {r.actor_employee_id for r in rows if r.actor_employee_id is not None} | {ctx.employee_id}
    acc_ids: set[UUID] = {r.actor_account_id for r in rows if r.actor_account_id is not None}
    if ctx.account_id is not None:
        acc_ids.add(ctx.account_id)
    employees_map = await _load_tenant_employees_map(tenant_session, emp_ids)
    accounts_map = await _load_platform_accounts_map(platform_session, acc_ids)
    items = [_serialize_tenant_audit_row(row, employees_map=employees_map, accounts_map=accounts_map) for row in rows]

    exporter_emp_name = employees_map.get(ctx.employee_id, ("未知员工", ""))[0]
    exporter_username = (
        accounts_map.get(ctx.account_id, ("未知账号", ""))[0]
        if ctx.account_id is not None
        else f"服务账号:{ctx.service_account_code or ctx.service_account_id}"
    )
    now = read_clock(clock)
    watermark = exports_service.build_watermark_text(
        exporter_display_name=exporter_emp_name,
        exporter_username=exporter_username,
        tenant_name=ctx.tenant_name,
        exported_at=now,
    )
    headers = [
        "发生时间",
        "审计类别",
        "执行者类型",
        "执行者",
        "操作动作",
        "目标类型",
        "目标编号",
        "结果",
        "拒绝原因",
        "请求编号",
        "明细",
    ]
    sheet_rows = [
        [
            _format_ts_shanghai(it.occurred_at),
            _CATEGORY_LABELS.get(it.category.value, it.category.value),
            it.actor_type.value,
            (
                f"{it.actor.display_name or ''}（{it.actor.employee_no or it.actor.username or ''}）"
                if it.actor is not None
                else (it.actor_description or it.actor_type.value)
            ),
            it.action_label,
            it.target_type,
            it.target_id or "",
            _OUTCOME_LABELS.get(it.outcome.value, it.outcome.value),
            it.denied_reason or "",
            it.request_id or "",
            _format_detail_for_xlsx(it.detail),
        ]
        for it in items
    ]
    xlsx_bytes = exports_service.render_xlsx_bytes(
        sheet_title="租户审计日志",
        watermark_text=watermark,
        headers=headers,
        rows=sheet_rows,
    )

    # 先写并提交租户 data_access 审计再返回文件；审计写入失败则不返回文件
    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.AUDIT_EXPORTED,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="tenant_audit_events",
        target_id="export",
        detail={
            "occurred_from": start_utc.isoformat(),
            "occurred_to": end_utc.isoformat(),
            "category_filter": payload.category.value if payload.category is not None else None,
            "action_filter": payload.action,
            "outcome_filter": payload.outcome.value if payload.outcome is not None else None,
            "row_count": len(items),
        },
    )
    await tenant_session.commit()
    if platform_session.in_transaction():
        await platform_session.rollback()

    date_tag = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
    return Response(
        content=xlsx_bytes,
        status_code=200,
        media_type=XLSX_MEDIA_TYPE,
        headers=_build_xlsx_download_headers(f"租户审计日志_{date_tag}.xlsx", f"tenant_audit_{date_tag}.xlsx"),
    )


async def find_platform_independence_violation(
    platform_session: AsyncSession,
    *,
    initiator_account_id: UUID,
    approver_account_id: UUID,
    window_start: datetime,
    window_end: datetime,
    check_admin_enable: bool = True,
) -> str | None:
    """高危审批 24h 独立性核验（平台审计侧）：检测发起人在窗口内是否启用过审批人或重置过其密码。"""
    actions = [AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value]
    if check_admin_enable:
        actions.append(AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value)

    rows = (
        await platform_session.execute(
            select(PlatformAuditLog.action, PlatformAuditLog.detail)
            .where(
                PlatformAuditLog.actor_account_id == initiator_account_id,
                PlatformAuditLog.target_id == str(approver_account_id),
                PlatformAuditLog.outcome == AuditOutcome.ALLOWED,
                PlatformAuditLog.action.in_(actions),
                PlatformAuditLog.occurred_at >= window_start,
                PlatformAuditLog.occurred_at <= window_end,
            )
            .order_by(PlatformAuditLog.occurred_at.desc())
        )
    ).all()
    for action_val, raw_detail in rows:
        if action_val == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value:
            return "password_reset_by_initiator"
        if (
            check_admin_enable
            and action_val == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
            and isinstance(raw_detail, dict)
            and raw_detail.get("to_status") == "enabled"
        ):
            return "enabled_by_initiator"
    return None


async def find_tenant_independence_violation(
    tenant_session: AsyncSession,
    *,
    initiator_account_id: UUID,
    approver_account_id: UUID,
    window_start: datetime,
    window_end: datetime,
) -> str | None:
    """高危审批 24h 独立性核验（租户审计侧）：检测发起人在窗口内是否启用过审批人的本租户成员关系。"""
    rows = (
        (
            await tenant_session.execute(
                select(TenantAuditEvent.detail)
                .where(
                    TenantAuditEvent.actor_account_id == initiator_account_id,
                    TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_STATUS_CHANGED.value,
                    TenantAuditEvent.outcome == TenantAuditOutcome.ALLOWED.value,
                    TenantAuditEvent.occurred_at >= window_start,
                    TenantAuditEvent.occurred_at <= window_end,
                )
                .order_by(TenantAuditEvent.occurred_at.desc())
            )
        )
        .scalars()
        .all()
    )
    target_acc = str(approver_account_id)
    for raw_detail in rows:
        if (
            isinstance(raw_detail, dict)
            and raw_detail.get("account_id") == target_acc
            and raw_detail.get("to_status") == "active"
        ):
            return "enabled_by_initiator"
    return None


async def count_recent_platform_audit_actions(
    platform_session: AsyncSession,
    *,
    action: AuditAction,
    actor_account_id: UUID,
    since: datetime,
) -> tuple[int, datetime | None]:
    """统计指定平台账号在时间窗口内的某平台审计动作次数与最早发生时间（供安全测试连接限频使用）。"""
    row = (
        await platform_session.execute(
            select(func.count(PlatformAuditLog.id), func.min(PlatformAuditLog.occurred_at)).where(
                PlatformAuditLog.action == action.value,
                PlatformAuditLog.actor_account_id == actor_account_id,
                PlatformAuditLog.occurred_at > since,
            )
        )
    ).one()
    return int(row[0] or 0), row[1]


async def count_recent_tenant_audit_actions(
    tenant_session: AsyncSession,
    *,
    action: TenantAuditAction,
    actor_account_id: UUID,
    since: datetime,
) -> tuple[int, datetime | None]:
    """统计指定账号在当前租户时间窗口内的某租户审计动作次数与最早发生时间（供安全测试连接限频使用）。"""
    row = (
        await tenant_session.execute(
            select(func.count(TenantAuditEvent.id), func.min(TenantAuditEvent.occurred_at)).where(
                TenantAuditEvent.action == action.value,
                TenantAuditEvent.actor_account_id == actor_account_id,
                TenantAuditEvent.occurred_at > since,
            )
        )
    ).one()
    return int(row[0] or 0), row[1]


async def list_actor_target_tenant_audit_events(
    tenant_session: AsyncSession,
    *,
    category: TenantAuditCategory,
    actor_account_id: UUID,
    target_type: str,
    target_id: str,
    actions: Sequence[TenantAuditAction],
    detail_equals: dict[str, str] | None = None,
    limit: int = 20,
) -> list[tuple[str, datetime, dict[str, object]]]:
    """查询指定操作人在本租户下针对单目标的近期审计动作、时间与明细（仅供本人运行历史等元数据读取）。"""
    stmt = select(TenantAuditEvent.action, TenantAuditEvent.occurred_at, TenantAuditEvent.detail).where(
        TenantAuditEvent.category == category,
        TenantAuditEvent.actor_account_id == actor_account_id,
        TenantAuditEvent.target_type == target_type,
        TenantAuditEvent.target_id == target_id,
        TenantAuditEvent.action.in_([action.value for action in actions]),
    )
    for key, expected in (detail_equals or {}).items():
        stmt = stmt.where(TenantAuditEvent.detail[key].astext == expected)
    rows = (await tenant_session.execute(stmt.order_by(TenantAuditEvent.occurred_at.desc()).limit(limit))).all()
    return [(action, occurred_at, dict(detail or {})) for action, occurred_at, detail in rows]


__all__ = [
    "AUDIT_PLATFORM_RETENTION_TASK_NAME",
    "MAX_AUDIT_QUERY_SPAN_DAYS",
    "RETENTION_TENANT_FANOUT_TASK_NAME",
    "RETENTION_TENANT_SWEEP_TASK_NAME",
    "PeriodicRetentionPayload",
    "PlatformRetentionResult",
    "TenantFanoutResult",
    "TenantRetentionResult",
    "TenantRetentionSweepPayload",
    "compute_effective_audit_cutoff",
    "count_recent_platform_audit_actions",
    "count_recent_tenant_audit_actions",
    "export_platform_audit_logs",
    "export_tenant_audit_events",
    "fanout_tenant_retention",
    "find_platform_independence_violation",
    "find_tenant_independence_violation",
    "list_actor_target_tenant_audit_events",
    "list_platform_audit_actions",
    "list_platform_audit_logs",
    "list_tenant_audit_actions",
    "list_tenant_audit_events",
    "run_platform_audit_retention",
    "run_retention_cli",
    "run_tenant_retention_sweep",
]
