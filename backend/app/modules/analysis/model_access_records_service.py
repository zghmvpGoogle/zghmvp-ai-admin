"""统一分析模型访问记录受权查询服务（Q2-10 / #385）。

不注册为 AI 工具：本模块属于数据访问审计与合规审阅查询边界，严禁开放给 AI 智能体自行调用。

核心权限与隔离不变量：
1. 普通成员（analysis:canvas:read，无 audit:log:read）：
   - 仅可查看本人记录（account_id == self 且 employee_id == self），且所绑定画布、画布当前引用来源
     及记录历史 source_ids 涉及的全部数据集来源当前均仍具备读权；
   - 请求 scope='tenant' 或指定他人 employee_id 立即 403；显式查询他人任务/会话或无权/已撤权画布/来源立即 403/404；
2. 受权审核员（同时具备 analysis:canvas:read 与 audit:log:read）：
   - 切换 scope='tenant' 后可审阅其他成员的访问记录，但仍强制逐条复核当前画布读权、画布当前来源读权
     与记录历史 source_ids 涉及的全部来源读权；
   - 无权访问的画布、定义损坏无法校验来源的画布或无权/已撤权数据来源记录一律过滤或拒绝，绝不越权窥探；
3. 零明文零密钥：仅返回脱敏标识（source_ids 为 dataset:<uuid> / excel:<node_id>）、
   字节/行数计数、实测 Token/费用与安全状态码。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Final, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.analysis_access import evaluate_dataset_access
from app.auth.authorization import TenantContext, refresh_tenant_grants
from app.auth.guard import UtcClock, read_clock, utc_now
from app.auth.permissions import ANALYSIS_CANVAS_READ, AUDIT_LOG_READ
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene
from app.db.tenant.ai import AiConversation
from app.db.tenant.analysis import (
    AnalysisAutonomousTask,
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisModelAccessRecord,
    DatasetModelAccessLevel,
)
from app.modules.analysis import schemas as dto
from app.modules.analysis.phase3_autonomous_schemas import (
    ModelAccessAttempt,
    ModelAccessOutcome,
    ModelAccessRecheckResult,
    ModelAccessRecordItem,
    ModelAccessRecordListResponse,
    ModelAccessScope,
    ModelAccessViewScope,
)
from app.modules.analysis.validation import (
    all_columns_for_definition,
    canvas_access,
    canvases_access_batch,
    has_permission,
    require_permission,
    stored_plan,
)

_SCAN_BATCH_SIZE: Final[int] = 200
# 大租户有界精确计数上限：受权可见条数不超过该值时返回精确总数，超过后截停扫描并返回 has_more + 游标（BL-043）。
_EXACT_COUNT_SCAN_CAP: Final[int] = 2000


def _extract_dataset_ids(source_ids: object) -> list[UUID]:
    if not isinstance(source_ids, list):
        return []
    result: list[UUID] = []
    for item in source_ids:
        if not isinstance(item, str) or not item.startswith("dataset:"):
            continue
        raw_uuid = item.removeprefix("dataset:")
        try:
            result.append(UUID(raw_uuid))
        except ValueError:
            continue
    return result


async def _prefetch_datasets(
    db: AsyncSession,
    dataset_ids: Iterable[UUID],
    datasets_by_id: dict[UUID, AnalysisDataset | None],
) -> None:
    missing = {ds_id for ds_id in dataset_ids if ds_id not in datasets_by_id}
    if not missing:
        return
    rows = (await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(missing)))).all()
    found = {row.id: row for row in rows}
    for ds_id in missing:
        datasets_by_id[ds_id] = found.get(ds_id)


async def _can_read_dataset_cached(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    dataset_id: UUID,
    target_project_id: UUID | None,
    datasets_by_id: dict[UUID, AnalysisDataset | None],
    access_cache: dict[tuple[UUID, UUID | None], bool],
) -> bool:
    cache_key = (dataset_id, target_project_id)
    if cache_key in access_cache:
        return access_cache[cache_key]
    if dataset_id not in datasets_by_id:
        datasets_by_id[dataset_id] = await db.get(AnalysisDataset, dataset_id)
    ds_row = datasets_by_id[dataset_id]
    if ds_row is None:
        access_cache[cache_key] = False
        return False
    ds_def = dto.DatasetDefinition.model_validate(ds_row.definition)
    decision = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=ds_row,
        target_project_id=target_project_id,
        required_operation="read",
        all_columns=all_columns_for_definition(ds_def),
    )
    allowed = bool(decision.allowed)
    access_cache[cache_key] = allowed
    return allowed


async def _canvas_sources_readable(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    canvas: AnalysisCanvas,
    datasets_by_id: dict[UUID, AnalysisDataset | None],
    access_cache: dict[tuple[UUID, UUID | None], bool],
    raise_on_corrupted: bool,
) -> bool:
    """校验画布当前定义引用的全部数据来源均对调用者可读；定义损坏时严格 Fail-Closed，严禁回退空图绕过检查。"""
    try:
        plan = stored_plan(canvas)
    except AppError:
        if raise_on_corrupted:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "画布定义无法解析，无法核验来源读取权限，已拒绝访问对应模型访问记录",
                detail={"reason": "canvas_definition_unverifiable", "canvas_id": str(canvas.id)},
            ) from None
        return False
    if plan.dataset_ids:
        await _prefetch_datasets(db, plan.dataset_ids, datasets_by_id)
    for ds_id in plan.dataset_ids:
        allowed = await _can_read_dataset_cached(
            db,
            ctx=ctx,
            dataset_id=ds_id,
            target_project_id=canvas.project_id,
            datasets_by_id=datasets_by_id,
            access_cache=access_cache,
        )
        if not allowed:
            return False
    return True


async def _require_readable_canvas_and_sources(
    db: AsyncSession,
    *,
    ctx: TenantContext,
    canvas_id: UUID,
    datasets_by_id: dict[UUID, AnalysisDataset | None],
    access_cache: dict[tuple[UUID, UUID | None], bool],
) -> AnalysisCanvas:
    """严格复核调用者（含合规审核员）对目标画布及其关联数据来源的当前读权。"""
    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "目标画布不存在或无权访问")
    access = await canvas_access(ctx, db, canvas)
    if not access.can_view:
        raise AppError(ErrorCode.NOT_FOUND, "目标画布不存在或无权访问")
    sources_ok = await _canvas_sources_readable(
        db,
        ctx=ctx,
        canvas=canvas,
        datasets_by_id=datasets_by_id,
        access_cache=access_cache,
        raise_on_corrupted=True,
    )
    if not sources_ok:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号缺少该画布关联数据来源的读取权限，无法查看对应模型访问记录",
            detail={"reason": "source_read_permission_denied", "canvas_id": str(canvas_id)},
        )
    return canvas


def _serialize_record(row: AnalysisModelAccessRecord) -> ModelAccessRecordItem:
    return ModelAccessRecordItem(
        id=int(row.id),
        run_id=row.run_id,
        scene=row.scene,
        access_scope=cast(ModelAccessScope, row.access_scope),
        canvas_id=row.canvas_id,
        task_id=row.task_id,
        conversation_id=row.conversation_id,
        employee_id=row.employee_id,
        attempt=cast(ModelAccessAttempt, row.attempt),
        request_no=int(row.request_no),
        provider_code=row.provider_code,
        model_id=row.model_id,
        model_name=row.model_name,
        key_source=row.key_source,
        effective_model_access_level=DatasetModelAccessLevel(row.effective_model_access_level),
        source_ids=[str(s) for s in (row.source_ids or []) if isinstance(s, str)],
        payload_bytes=int(row.payload_bytes),
        catalog_count=int(row.catalog_count),
        group_count=int(row.group_count),
        sample_row_count=int(row.sample_row_count),
        input_tokens=int(row.input_tokens),
        output_tokens=int(row.output_tokens),
        cost_cny=f"{row.cost_cny:.6f}",
        latency_ms=int(row.latency_ms),
        dispatched_to_provider=bool(row.dispatched_to_provider),
        outcome=cast(ModelAccessOutcome, row.outcome),
        recheck_result=cast(ModelAccessRecheckResult, row.recheck_result),
        denied_reason=row.denied_reason,
        created_at=row.created_at,
    )


async def list_model_access_records(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    canvas_id: UUID | None = None,
    task_id: UUID | None = None,
    conversation_id: UUID | None = None,
    run_id: UUID | None = None,
    access_scope: ModelAccessScope | None = None,
    outcome: ModelAccessOutcome | None = None,
    recheck_result: ModelAccessRecheckResult | None = None,
    effective_model_access_level: DatasetModelAccessLevel | None = None,
    scope: ModelAccessViewScope = "mine",
    employee_id: UUID | None = None,
    page: int = 1,
    page_size: int = 20,
    cursor_created_at: datetime | None = None,
    cursor_id: int | None = None,
    clock: UtcClock = utc_now,
) -> ModelAccessRecordListResponse:
    """按画布/任务/会话受权分页查询模型访问记录，强制实时复核画布读权与关联来源读权。"""
    if (cursor_created_at is None) != (cursor_id is None):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "游标分页必须同时提供 cursor_created_at 与 cursor_id",
            detail={"reason": "invalid_cursor_pair"},
        )
    now = read_clock(clock)
    fresh_ctx = await refresh_tenant_grants(ctx, db, platform_session=platform, now=now)
    require_permission(fresh_ctx, ANALYSIS_CANVAS_READ)
    actor_employee_id = fresh_ctx.employee_id
    actor_account_id = fresh_ctx.account_id
    if actor_employee_id is None or actor_account_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "模型访问记录查询仅面向租户员工会话")

    can_audit_tenant = has_permission(fresh_ctx, AUDIT_LOG_READ)
    if scope == "tenant" and not can_audit_tenant:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "当前账号缺少租户审计日志查看权限，无法切换到全租户模型访问审阅视图",
            detail={"reason": "audit_read_permission_required"},
        )
    if employee_id is not None and employee_id != actor_employee_id and (not can_audit_tenant or scope != "tenant"):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "普通成员仅可查看本人的模型访问记录，禁止按其他员工编号查询",
            detail={"reason": "other_employee_records_forbidden"},
        )

    datasets_by_id: dict[UUID, AnalysisDataset | None] = {}
    dataset_access_cache: dict[tuple[UUID, UUID | None], bool] = {}
    readable_canvases: dict[UUID, AnalysisCanvas] = {}

    if canvas_id is not None:
        readable_canvases[canvas_id] = await _require_readable_canvas_and_sources(
            db,
            ctx=fresh_ctx,
            canvas_id=canvas_id,
            datasets_by_id=datasets_by_id,
            access_cache=dataset_access_cache,
        )

    if task_id is not None:
        task_row = await db.get(AnalysisAutonomousTask, task_id)
        if task_row is None:
            raise AppError(ErrorCode.NOT_FOUND, "目标自主探索任务不存在或无权访问")
        if scope != "tenant" and (
            task_row.owner_employee_id != actor_employee_id or task_row.owner_account_id != actor_account_id
        ):
            raise AppError(ErrorCode.NOT_FOUND, "目标自主探索任务不存在或无权访问")
        if canvas_id is not None and task_row.canvas_id != canvas_id:
            raise AppError(ErrorCode.NOT_FOUND, "目标自主探索任务与指定画布不匹配")
        if task_row.canvas_id not in readable_canvases:
            readable_canvases[task_row.canvas_id] = await _require_readable_canvas_and_sources(
                db,
                ctx=fresh_ctx,
                canvas_id=task_row.canvas_id,
                datasets_by_id=datasets_by_id,
                access_cache=dataset_access_cache,
            )

    if conversation_id is not None:
        conv_row = (
            await db.execute(
                sa.select(AiConversation.account_id, AiConversation.employee_id, AiConversation.canvas_id).where(
                    AiConversation.id == conversation_id,
                    AiConversation.scene == AiScene.ANALYSIS_CHAT,
                )
            )
        ).one_or_none()
        if conv_row is None:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析会话不存在或无权访问")
        conv_acct_id, conv_emp_id, conv_canvas_id = conv_row
        if scope != "tenant" and (conv_emp_id != actor_employee_id or conv_acct_id != actor_account_id):
            raise AppError(ErrorCode.NOT_FOUND, "目标分析会话不存在或无权访问")
        if canvas_id is not None and conv_canvas_id != canvas_id:
            raise AppError(ErrorCode.NOT_FOUND, "目标分析会话与指定画布不匹配")
        if conv_canvas_id is not None and conv_canvas_id not in readable_canvases:
            readable_canvases[conv_canvas_id] = await _require_readable_canvas_and_sources(
                db,
                ctx=fresh_ctx,
                canvas_id=conv_canvas_id,
                datasets_by_id=datasets_by_id,
                access_cache=dataset_access_cache,
            )

    base_stmt = sa.select(AnalysisModelAccessRecord)
    if scope != "tenant":
        # 本人视角严格同时绑定 account_id 与 employee_id
        base_stmt = base_stmt.where(
            AnalysisModelAccessRecord.account_id == actor_account_id,
            AnalysisModelAccessRecord.employee_id == actor_employee_id,
        )
    elif employee_id is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.employee_id == employee_id)

    if canvas_id is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.canvas_id == canvas_id)
    if task_id is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.task_id == task_id)
    if conversation_id is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.conversation_id == conversation_id)
    if run_id is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.run_id == run_id)
    if access_scope is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.access_scope == access_scope)
    if outcome is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.outcome == outcome)
    if recheck_result is not None:
        base_stmt = base_stmt.where(AnalysisModelAccessRecord.recheck_result == recheck_result)
    if effective_model_access_level is not None:
        base_stmt = base_stmt.where(
            AnalysisModelAccessRecord.effective_model_access_level == effective_model_access_level.value
        )

    # 通用列表批量判定画布读权与画布当前引用来源读权，并直接下推 SQL WHERE，消除全租户 N+1。
    canvas_checked: dict[UUID, AnalysisCanvas | None] = dict(readable_canvases)
    if canvas_id is None and task_id is None and conversation_id is None:
        distinct_canvas_ids = [
            cid
            for cid in (
                await db.scalars(
                    base_stmt.with_only_columns(AnalysisModelAccessRecord.canvas_id)
                    .where(AnalysisModelAccessRecord.canvas_id.is_not(None))
                    .distinct()
                )
            ).all()
            if cid is not None
        ]
        if distinct_canvas_ids:
            canvas_rows = list(
                (await db.scalars(sa.select(AnalysisCanvas).where(AnalysisCanvas.id.in_(distinct_canvas_ids)))).all()
            )
            access_map = await canvases_access_batch(fresh_ctx, db, canvas_rows)
            canvases_by_id = {c.id: c for c in canvas_rows}
            for cid in distinct_canvas_ids:
                cobj = canvases_by_id.get(cid)
                if cobj is None:
                    canvas_checked[cid] = None
                    continue
                acc = access_map.get(cid)
                if acc is None or not acc.can_view:
                    canvas_checked[cid] = None
                    continue
                if await _canvas_sources_readable(
                    db,
                    ctx=fresh_ctx,
                    canvas=cobj,
                    datasets_by_id=datasets_by_id,
                    access_cache=dataset_access_cache,
                    raise_on_corrupted=False,
                ):
                    canvas_checked[cid] = cobj
                else:
                    canvas_checked[cid] = None
        allowed_canvas_ids = [cid for cid, cobj in canvas_checked.items() if cobj is not None]
        if allowed_canvas_ids:
            base_stmt = base_stmt.where(
                sa.or_(
                    AnalysisModelAccessRecord.canvas_id.is_(None),
                    AnalysisModelAccessRecord.canvas_id.in_(allowed_canvas_ids),
                )
            )
        else:
            base_stmt = base_stmt.where(AnalysisModelAccessRecord.canvas_id.is_(None))

    # 游标分批扫描（绝不一次性将全租户历史全量读入内存），同时逐批预取数据集复核历史 source_ids 读权。
    # - 提供 keyset 游标时：仅收集 page_size + 1 条即停止（大租户稳定 O(page_size) 时延）；
    # - 未提供游标时：在 _EXACT_COUNT_SCAN_CAP 内精确计数，超出后且已满足当前页 + 探测到下一页即停止扫描。
    use_cursor = cursor_created_at is not None and cursor_id is not None
    start = 0 if use_cursor else (page - 1) * page_size
    end = page_size if use_cursor else start + page_size
    exact_stop_threshold = (page_size + 1) if use_cursor else max(end + 1, _EXACT_COUNT_SCAN_CAP + 1)
    total = 0
    has_more = False
    total_is_estimated = use_cursor
    page_items: list[ModelAccessRecordItem] = []
    scan_ts: datetime | None = cursor_created_at
    scan_id: int | None = cursor_id

    stopped_early = False
    while True:
        chunk_stmt = base_stmt
        if scan_ts is not None and scan_id is not None:
            chunk_stmt = chunk_stmt.where(
                sa.tuple_(AnalysisModelAccessRecord.created_at, AnalysisModelAccessRecord.id)
                < sa.tuple_(scan_ts, scan_id)
            )
        chunk_stmt = chunk_stmt.order_by(
            AnalysisModelAccessRecord.created_at.desc(),
            AnalysisModelAccessRecord.id.desc(),
        ).limit(_SCAN_BATCH_SIZE)
        chunk = list((await db.scalars(chunk_stmt)).all())
        if not chunk:
            break

        # 批量预取本批记录尚未校验的画布与数据集，消除 N+1。
        missing_cids = {r.canvas_id for r in chunk if r.canvas_id is not None and r.canvas_id not in canvas_checked}
        if missing_cids:
            extra_canvases = list(
                (await db.scalars(sa.select(AnalysisCanvas).where(AnalysisCanvas.id.in_(missing_cids)))).all()
            )
            extra_access = await canvases_access_batch(fresh_ctx, db, extra_canvases)
            extra_by_id = {c.id: c for c in extra_canvases}
            for cid in missing_cids:
                cobj = extra_by_id.get(cid)
                acc = extra_access.get(cid) if cobj is not None else None
                if cobj is None or acc is None or not acc.can_view:
                    canvas_checked[cid] = None
                elif await _canvas_sources_readable(
                    db,
                    ctx=fresh_ctx,
                    canvas=cobj,
                    datasets_by_id=datasets_by_id,
                    access_cache=dataset_access_cache,
                    raise_on_corrupted=False,
                ):
                    canvas_checked[cid] = cobj
                else:
                    canvas_checked[cid] = None

        chunk_ds_ids: set[UUID] = set()
        for row in chunk:
            chunk_ds_ids.update(_extract_dataset_ids(row.source_ids))
        if chunk_ds_ids:
            await _prefetch_datasets(db, chunk_ds_ids, datasets_by_id)

        for row in chunk:
            target_project_id: UUID | None = None
            if row.canvas_id is not None:
                cobj = canvas_checked.get(row.canvas_id)
                if cobj is None:
                    continue
                target_project_id = cobj.project_id

            ds_ids = _extract_dataset_ids(row.source_ids)
            sources_ok = True
            for ds_id in ds_ids:
                if not await _can_read_dataset_cached(
                    db,
                    ctx=fresh_ctx,
                    dataset_id=ds_id,
                    target_project_id=target_project_id,
                    datasets_by_id=datasets_by_id,
                    access_cache=dataset_access_cache,
                ):
                    sources_ok = False
                    break
            if not sources_ok:
                continue

            if start <= total < end:
                page_items.append(_serialize_record(row))
            elif total >= end:
                has_more = True
            total += 1
            if total >= exact_stop_threshold:
                stopped_early = True
                break

        if stopped_early:
            total_is_estimated = True
            if use_cursor:
                has_more = True
            break
        if len(chunk) < _SCAN_BATCH_SIZE:
            break
        scan_ts = chunk[-1].created_at
        scan_id = int(chunk[-1].id)

    if not use_cursor and not stopped_early:
        has_more = end < total

    last_item = page_items[-1] if (page_items and has_more) else None
    return ModelAccessRecordListResponse(
        items=page_items,
        total=len(page_items) if use_cursor else (total - 1 if stopped_early else total),
        page=page,
        page_size=page_size,
        can_audit_tenant=can_audit_tenant,
        has_more=has_more,
        total_is_estimated=total_is_estimated,
        next_cursor_created_at=last_item.created_at if last_item is not None else None,
        next_cursor_id=last_item.id if last_item is not None else None,
    )


__all__ = [
    "list_model_access_records",
]
