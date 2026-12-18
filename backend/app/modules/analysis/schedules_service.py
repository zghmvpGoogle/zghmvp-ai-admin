"""第三阶段定时与数据更新触发调度、幂等交付台账与自动定期报告人工复核门禁服务（P3-03 / #350，Q37 / Q46）。

不注册为 AI 工具：创建/修改/启停后台定时调度会持续触发无人值守数据计算与交付，自动定期报告人工复核审批会发布不可变
正式报告快照，二者均属于高影响治理写操作，仅由显式人类管理接口与受控后台任务调度入口调用，严禁开放给 AI 智能体。

核心安全与工程不变量：
1. 临时 Excel 红线：目标画布、派生集来源画布或报告引用画布中含未持久化临时 ExcelNode 时，创建、更新、恢复及执行前
   一律 Fail-Fast 返回 422 VALIDATION_FAILED（reason='schedule_temp_excel_forbidden'）；
2. 项目隔离与写守卫：项目内调度严格沿用分析项目成员角色校验（非成员返回 404，归档项目或无写权角色返回 403）；
   所有写操作经 enter_tenant_write_guard 与人类员工身份绑定核验，服务账号与排障会话一律拒绝；
3. 实时撤权即阻断：每次触发或执行调度前，按负责人实时账号/成员状态、项目成员角色与全部上游来源有效授权
   （含派生数据集血缘递归复核，自动定期报告强制校验 run ∩ export + code/combine）重新核验；
   一旦负责人被停用、移出项目或撤销任一上游授权，立即中止且绝不执行、绝不交付，将运行台账标记为
   blocked_revoked、将调度标记为 revoked，并写入 ANALYSIS_SCHEDULE_RUN（outcome=DENIED）审计；
4. 幂等交付台账：依托数据库唯一约束 idempotency_key 与 delivered_at 落账时间戳，已交付或已终态/待复核的重复触发
   直接幂等返回已有台账（deduplicated=True，绝不重复执行、绝不二次交付）；前次瞬时失败且 delivered_at 为空时，
   重试同一 idempotency_key 复用原记录并递增 attempt_count，成功后仅落账一次 delivered_at；
5. 自动定期报告人工复核门禁（Q46）：auto_report 调度运行仅生成脱敏草稿快照（draft_report_snapshot_json）并停留在
   pending_review、delivered_at 保持为空，严禁自动改写 analysis_report_snapshots；仅人类审核人经 write_guard 与
   实时 run ∩ export（含防并发换源撤权复核）批准后，才原子发布不可变 AnalysisReportSnapshot 并落账 delivered_at。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    EffectiveDatasetAccess,
    evaluate_dataset_access,
    evaluate_project_access,
    list_accessible_project_ids,
)
from app.auth.authorization import align_read_grants_to_snapshot, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel, is_field_level_at_least, mask_phone
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import ensure_tenant_config_loaded, get_active_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan as PlatformPlan
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
)
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDerivedSnapshot,
    AnalysisReport,
    AnalysisReportMode,
    AnalysisReportSnapshot,
    AnalysisReportTemplate,
    AnalysisSchedule,
    AnalysisScheduleRun,
    AnalysisScheduleRunStatus,
    AnalysisScheduleStatus,
    AnalysisScheduleTargetKind,
    AnalysisScheduleTriggerKind,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.files import FileCategory, FileStatus
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import DatasetNode, ExcelNode, Scalar, SortNode
from app.engine.analytics.plan import Parameter, Plan, digest
from app.modules.analysis import (
    derived_service,
    export_service,
    quotas_service,
    report_assets,
    report_templates_service,
    reports_service,
    scope_verify,
)
from app.modules.analysis import phase2_assets_schemas as p2a
from app.modules.analysis import phase2_deliverables_schemas as p2d
from app.modules.analysis import phase3_schedules_schemas as dto
from app.modules.analysis.org_match_service import capture_org_match_scope
from app.modules.analysis.schedule_triggers import (
    dispatch_due_cron_schedules_in_tx,
    schedule_depends_on_dataset,
)
from app.modules.analysis.validation import (
    all_columns_for_definition,
    analysis_limits,
    canvas_access,
    has_permission,
    require_permission,
    stored_plan,
)
from app.modules.files import service as files_service
from app.tasks.dispatch import (
    TaskCenterMeta,
    TaskKindDescriptor,
    TaskVisibility,
    TaskWorkspace,
    enqueue_tenant_task,
    register_task_kind,
)
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

# 登记租户级分析调度异步任务类型（与任务中心元数据校验同源，重复登记幂等）
register_task_kind(
    TaskKindDescriptor(
        kind=dto.ANALYSIS_SCHEDULE_TASK_NAME,
        kind_label="分析定时与触发调度",
        workspace=TaskWorkspace.TENANT,
        default_visibility=TaskVisibility.LISTED,
        progress_total_known=False,
    )
)

type DeliveryHook = Callable[[AnalysisSchedule, AnalysisScheduleRun], Awaitable[None]]

logger = logging.getLogger(__name__)
_EMBEDDED_PHONE_RE = re.compile(r"(?<!\d)1\d{10}(?!\d)")
_MAX_ERROR_MESSAGE_LEN = 500
_STALE_RUNNING_TIMEOUT_SECONDS = 300
_TERMINAL_OR_HOLDING_STATUSES = frozenset(
    {
        AnalysisScheduleRunStatus.SUCCEEDED.value,
        AnalysisScheduleRunStatus.PUBLISHED.value,
        AnalysisScheduleRunStatus.PENDING_REVIEW.value,
        AnalysisScheduleRunStatus.BLOCKED_REVOKED.value,
        AnalysisScheduleRunStatus.SKIPPED_DUPLICATE.value,
    }
)


def _sanitize_text(text: str | None, *, max_len: int = _MAX_ERROR_MESSAGE_LEN) -> str | None:
    if text is None:
        return None
    cleaned = _EMBEDDED_PHONE_RE.sub(lambda m: mask_phone(m.group(0)), text.strip())
    if not cleaned:
        return None
    return cleaned[:max_len]


def _require_schedule_employee(ctx: TenantContext) -> tuple[UUID, UUID]:
    """确保分析调度与复核门禁仅由本租户人类员工访问，阻断排障会话与服务账号。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "定时调度与自动报告复核仅供本租户员工使用")
    account_id = ctx.require_human_account_id("定时调度与自动报告复核仅供本租户员工使用")
    return account_id, ctx.employee_id


async def _evaluate_schedule_access(
    ctx: TenantContext,
    db: AsyncSession,
    row: AnalysisSchedule,
) -> tuple[bool, bool]:
    """返回当前用户对单条调度的 (can_read, can_edit)。"""
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            return False, False
        return True, (not proj.archived) and proj.can_edit_assets and has_permission(ctx, ANALYSIS_CANVAS_MANAGE)

    # BL-056：独立私有调度仅归属所有者可见/维护，普通全局管理码不得查看、修改或触发他人私有调度。
    is_owner = row.owner_employee_id == ctx.employee_id
    if is_owner:
        return True, has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
    return False, False


def _to_schedule_item(row: AnalysisSchedule, *, can_edit: bool) -> dto.ScheduleItem:
    return dto.ScheduleItem(
        id=row.id,
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        target_kind=AnalysisScheduleTargetKind(row.target_kind),
        canvas_id=row.canvas_id,
        derived_dataset_id=row.derived_dataset_id,
        report_id=row.report_id,
        report_template_id=row.report_template_id,
        trigger_kind=AnalysisScheduleTriggerKind(row.trigger_kind),
        cron_expr=row.cron_expr,
        timezone=row.timezone,
        status=AnalysisScheduleStatus(row.status),
        parameters=dict(row.parameters_json or {}),
        delivery_config=dict(row.delivery_config_json or {}),
        owner_account_id=row.owner_account_id,
        owner_employee_id=row.owner_employee_id,
        next_run_at=row.next_run_at,
        last_run_at=row.last_run_at,
        last_run_status=AnalysisScheduleRunStatus(row.last_run_status) if row.last_run_status else None,
        version=row.version,
        can_edit=can_edit,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _summarize_draft_report_snapshot(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """提炼自动定期报告待复核草稿的安全元数据摘要（严禁在运行台账中泄露 frozen_blocks[].rows 业务明细行）。"""
    if not isinstance(raw, Mapping):
        return None
    raw_frozen = raw.get("frozen_blocks")
    frozen_blocks_count = len(raw_frozen) if isinstance(raw_frozen, list) else 0
    raw_summaries = raw.get("block_summaries")
    block_summaries = (
        [dict(item) for item in raw_summaries if isinstance(item, Mapping)] if isinstance(raw_summaries, list) else []
    )
    raw_sources = raw.get("source_versions")
    source_versions = (
        [dict(item) for item in raw_sources if isinstance(item, Mapping)] if isinstance(raw_sources, list) else []
    )
    return {
        "schema_version": raw.get("schema_version", 1),
        "report_id": raw.get("report_id"),
        "report_version": raw.get("report_version"),
        "report_template_id": raw.get("report_template_id"),
        "template_version": raw.get("template_version"),
        "title": raw.get("title"),
        "publish_note": raw.get("publish_note"),
        "generated_at": raw.get("generated_at"),
        "generated_by_employee_id": raw.get("generated_by_employee_id"),
        "draft_sha256": raw.get("draft_sha256"),
        "block_summaries": block_summaries,
        "source_versions": source_versions,
        "frozen_blocks_count": frozen_blocks_count,
    }


def _to_run_item(row: AnalysisScheduleRun, *, deduplicated: bool = False) -> dto.ScheduleRunItem:
    trigger_src: dto.TriggerSource = (
        "cron"
        if row.trigger_source == "cron"
        else "source_update"
        if row.trigger_source == "source_update"
        else "manual"
    )
    return dto.ScheduleRunItem(
        id=row.id,
        schedule_id=row.schedule_id,
        idempotency_key=row.idempotency_key,
        trigger_source=trigger_src,
        status=AnalysisScheduleRunStatus(row.status),
        attempt_count=row.attempt_count,
        outbox_id=row.outbox_id,
        result_summary=dict(row.result_summary_json or {}),
        draft_report_snapshot=_summarize_draft_report_snapshot(row.draft_report_snapshot_json),
        reviewed_by_employee_id=row.reviewed_by_employee_id,
        reviewed_at=row.reviewed_at,
        published_snapshot_version=row.published_snapshot_version,
        delivered_at=row.delivered_at,
        error_code=row.error_code,
        error_message=row.error_message,
        started_at=row.started_at,
        finished_at=row.finished_at,
        created_at=row.created_at,
        deduplicated=deduplicated,
    )


def build_idempotency_key(
    schedule_id: UUID,
    trigger_source: str,
    *,
    now: datetime,
    explicit_key: str | None = None,
    window_key: str | None = None,
) -> str:
    """按显式键或 (schedule_id + trigger_source + 时间窗/版本) 确定性构造 <= 128 字符的幂等键。"""
    if explicit_key is not None and explicit_key.strip():
        clean = explicit_key.strip()
        if len(clean) > 128:
            raise AppError(ErrorCode.VALIDATION_FAILED, "幂等键 idempotency_key 长度不能超过 128 个字符")
        return clean
    if window_key is not None and window_key.strip():
        candidate = f"sched:{schedule_id.hex}:{trigger_source}:{window_key.strip()}"
        if len(candidate) <= 128:
            return candidate
        digest_suffix = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:24]
        return f"sched:{schedule_id.hex}:{trigger_source}:{digest_suffix}"
    bucket = now.astimezone(UTC).strftime("%Y%m%dT%H%M")
    return f"sched:{schedule_id.hex}:{trigger_source}:{bucket}"


def _canvas_contains_temp_excel(canvas: AnalysisCanvas) -> bool:
    """核查画布定义（原始节点字典与解析计划）是否包含任何未持久化临时 ExcelNode（解析失败时 Fail-Closed 抛错）。"""
    raw_def = canvas.definition if isinstance(canvas.definition, Mapping) else {}
    raw_nodes = raw_def.get("nodes")
    if isinstance(raw_nodes, list):
        for raw_node in raw_nodes:
            if isinstance(raw_node, Mapping) and str(raw_node.get("type", "")).lower() == "excel":
                return True
    plan = stored_plan(canvas)
    return any(isinstance(node, ExcelNode) for node in plan.nodes)


async def _assert_no_temp_excel_for_target(
    db: AsyncSession,
    *,
    target_kind: AnalysisScheduleTargetKind,
    canvas_id: UUID | None,
    derived_dataset_id: UUID | None,
    report_id: UUID | None,
    report_template_id: UUID | None = None,
) -> None:
    """严格拦截含临时 ExcelNode 的画布、派生集源画布、报告或报告模板引用画布（Fail-Fast 422）。"""
    canvas_ids_to_check: list[UUID] = []

    if target_kind is AnalysisScheduleTargetKind.CANVAS_RUN and canvas_id is not None:
        canvas_ids_to_check.append(canvas_id)
    elif target_kind is AnalysisScheduleTargetKind.DERIVED_REFRESH and derived_dataset_id is not None:
        ds = await db.get(AnalysisDataset, derived_dataset_id)
        if ds is not None:
            binding = scope_verify._parse_derived_binding(ds)
            if binding is not None and binding.source_canvas_id is not None:
                canvas_ids_to_check.append(binding.source_canvas_id)
            latest_snap = await db.scalar(
                sa.select(AnalysisDerivedSnapshot)
                .where(AnalysisDerivedSnapshot.dataset_id == ds.id)
                .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
                .limit(1)
            )
            if (
                latest_snap is not None
                and latest_snap.source_canvas_id is not None
                and latest_snap.source_canvas_id not in canvas_ids_to_check
            ):
                canvas_ids_to_check.append(latest_snap.source_canvas_id)
    elif target_kind is AnalysisScheduleTargetKind.AUTO_REPORT and report_id is not None:
        report = await db.get(AnalysisReport, report_id)
        if report is not None:
            seen: set[UUID] = set()
            for raw_cid in report.canvas_ids or []:
                with contextlib.suppress(ValueError):
                    cid = UUID(str(raw_cid))
                    if cid not in seen:
                        seen.add(cid)
                        canvas_ids_to_check.append(cid)
            for raw_block in report.blocks_json or []:
                if isinstance(raw_block, Mapping) and raw_block.get("canvas_id"):
                    with contextlib.suppress(ValueError):
                        cid = UUID(str(raw_block["canvas_id"]))
                        if cid not in seen:
                            seen.add(cid)
                            canvas_ids_to_check.append(cid)
    elif target_kind is AnalysisScheduleTargetKind.AUTO_REPORT and report_template_id is not None:
        template = await db.get(AnalysisReportTemplate, report_template_id)
        if template is not None:
            seen_tpl: set[UUID] = set()
            for raw_block in template.blocks_json or []:
                if isinstance(raw_block, Mapping) and raw_block.get("canvas_id"):
                    with contextlib.suppress(ValueError):
                        cid = UUID(str(raw_block["canvas_id"]))
                        if cid not in seen_tpl:
                            seen_tpl.add(cid)
                            canvas_ids_to_check.append(cid)

    for cid in canvas_ids_to_check:
        canvas = await db.get(AnalysisCanvas, cid)
        if canvas is not None and _canvas_contains_temp_excel(canvas):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "目标分析资产包含未持久化临时表格（Excel）节点，禁止创建或执行后台调度，请先显式保存为持久化文件数据集",
                detail={"reason": "schedule_temp_excel_forbidden", "canvas_id": str(canvas.id)},
            )


def _validate_canvas_delivery_config(
    plan: Plan,
    delivery_config: Mapping[str, Any] | None,
) -> None:
    """写前校验画布调度的目标节点与输出端口配置（允许空配置表示执行全部终端分支）。"""
    if not delivery_config:
        return
    raw_node = delivery_config.get("node_id")
    raw_port = delivery_config.get("port")
    node_id = raw_node.strip() if isinstance(raw_node, str) and raw_node.strip() else None
    port = raw_port.strip() if isinstance(raw_port, str) and raw_port.strip() else None
    if port is not None and node_id is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "指定调度输出端口时必须同时指定目标节点")
    if node_id is None:
        return
    target_node = next((n for n in plan.nodes if n.id == node_id), None)
    if target_node is None or not target_node.info.outputs:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"调度目标节点「{node_id}」不存在于画布中或没有可执行输出端口",
            detail={"node_id": node_id},
        )
    if port is not None and port not in {p.name for p in target_node.info.outputs}:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"调度目标节点「{node_id}」不存在输出端口「{port}」",
            detail={"node_id": node_id, "port": port},
        )


async def _validate_schedule_target_on_write(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    requested_project_id: UUID | None,
    target_kind: AnalysisScheduleTargetKind,
    canvas_id: UUID | None,
    derived_dataset_id: UUID | None,
    report_id: UUID | None,
    report_template_id: UUID | None = None,
    delivery_config: Mapping[str, Any] | None = None,
) -> UUID | None:
    """校验调度目标存在、归属项目一致且调用者具有相应非归档项目写权与无临时 Excel 红线。"""
    if requested_project_id is not None:
        req_proj = await evaluate_project_access(db, ctx=ctx, project_id=requested_project_id)
        if not req_proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if req_proj.archived or not req_proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许管理分析调度")

    target_project_id: UUID | None = None

    if target_kind is AnalysisScheduleTargetKind.CANVAS_RUN:
        assert canvas_id is not None
        canvas = await db.get(AnalysisCanvas, canvas_id)
        c_access = await canvas_access(ctx, db, canvas) if canvas is not None else None
        if canvas is None or c_access is None or not c_access.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "调度目标画布不存在")
        if not c_access.can_run:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前分享权限或项目角色未开放运行该画布，无法创建定时调度",
                detail={"reason": "canvas_run_denied"},
            )
        _validate_canvas_delivery_config(stored_plan(canvas), delivery_config)
        target_project_id = canvas.project_id
    elif target_kind is AnalysisScheduleTargetKind.DERIVED_REFRESH:
        assert derived_dataset_id is not None
        require_permission(ctx, ANALYSIS_DATASET_MANAGE)
        ds = await db.get(AnalysisDataset, derived_dataset_id)
        if ds is None:
            raise AppError(ErrorCode.NOT_FOUND, "调度目标派生数据集不存在")
        if ds.project_id is not None:
            ds_proj = await evaluate_project_access(db, ctx=ctx, project_id=ds.project_id)
            if not ds_proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "调度目标派生数据集不存在")
            if ds_proj.archived or not ds_proj.can_edit_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许调度该派生数据集")
        else:
            # BL-056：独立私有派生数据集仅所有者或显式获授 edit 策略者可绑定刷新调度。
            if ds.owner_employee_id != ctx.employee_id:
                raw_derived = ds.definition.get("derived") if isinstance(ds.definition, Mapping) else None
                raw_cols = raw_derived.get("columns") if isinstance(raw_derived, Mapping) else None
                ds_cols = list(raw_cols) if isinstance(raw_cols, Mapping) else []
                edit_acc = await evaluate_dataset_access(
                    db,
                    ctx=ctx,
                    dataset=ds,
                    target_project_id=None,
                    required_operation="edit",
                    all_columns=ds_cols,
                )
                if not edit_acc.allowed:
                    read_acc = await evaluate_dataset_access(
                        db,
                        ctx=ctx,
                        dataset=ds,
                        target_project_id=None,
                        required_operation="read",
                        all_columns=ds_cols,
                    )
                    if not read_acc.allowed:
                        raise AppError(ErrorCode.NOT_FOUND, "调度目标派生数据集不存在")
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号无权调度刷新该独立私有派生数据集")
        if scope_verify._parse_derived_binding(ds) is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "仅显式派生数据集支持配置刷新调度")
        latest_snap = await db.scalar(
            sa.select(AnalysisDerivedSnapshot)
            .where(AnalysisDerivedSnapshot.dataset_id == ds.id)
            .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
            .limit(1)
        )
        if latest_snap is None or latest_snap.source_canvas_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "派生数据集缺少有效的来源画布，无法创建刷新调度")
        src_canvas = await db.get(AnalysisCanvas, latest_snap.source_canvas_id)
        src_access = await canvas_access(ctx, db, src_canvas) if src_canvas is not None else None
        if src_canvas is None or src_access is None or not src_access.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "派生数据集关联的来源画布不可用")
        if not src_access.can_run or not src_access.can_export:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "当前分享权限未开放从来源画布刷新派生数据集，无法创建调度",
                detail={"reason": "canvas_export_denied"},
            )
        target_project_id = ds.project_id
    else:
        if report_id is not None:
            report = await db.get(AnalysisReport, report_id)
            if report is None:
                raise AppError(ErrorCode.NOT_FOUND, "调度目标分析报告不存在")
            rep_caps = await reports_service.evaluate_report_capabilities(ctx, db, report)
            if not rep_caps.can_view:
                raise AppError(ErrorCode.NOT_FOUND, "调度目标分析报告不存在")
            if not rep_caps.can_edit or not rep_caps.can_run or not rep_caps.can_export:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前角色、分享权限或项目归档状态不允许为该报告创建自动定期发布调度",
                    detail={"reason": "report_schedule_denied"},
                )
            target_project_id = report.project_id
        else:
            assert report_template_id is not None
            template = await db.get(AnalysisReportTemplate, report_template_id)
            if template is None:
                raise AppError(ErrorCode.NOT_FOUND, "调度目标报告模板不存在")
            can_read_tpl, _ = await report_templates_service.evaluate_template_access(ctx, db, template)
            if not can_read_tpl:
                raise AppError(ErrorCode.NOT_FOUND, "调度目标报告模板不存在")
            tpl_blocks = [p2d.ReportBlock.model_validate(item) for item in (template.blocks_json or [])]
            for blk in tpl_blocks:
                if blk.block_type in {"text", "image"} or (blk.block_type == "ai_conclusion" and blk.canvas_id is None):
                    continue
                if blk.canvas_id is None or blk.node_id is None:
                    raise AppError(ErrorCode.VALIDATION_FAILED, "报告模板存在缺少画布或节点绑定的数据块")
                cv = await db.get(AnalysisCanvas, blk.canvas_id)
                cv_access = await canvas_access(ctx, db, cv) if cv is not None else None
                if cv is None or cv_access is None or not cv_access.can_run or not cv_access.can_export:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "当前账号缺少报告模板关联画布的运行或导出权限，无法创建自动定期报告调度",
                        detail={"reason": "template_canvas_schedule_denied"},
                    )
            target_project_id = template.project_id

    if requested_project_id is not None and target_project_id != requested_project_id:
        raise AppError(ErrorCode.VALIDATION_FAILED, "调度目标资产与指定的分析项目归属不一致")

    resolved_project_id = requested_project_id if requested_project_id is not None else target_project_id
    if resolved_project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=resolved_project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        if proj.archived or not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许管理分析调度")

    await _assert_no_temp_excel_for_target(
        db,
        target_kind=target_kind,
        canvas_id=canvas_id,
        derived_dataset_id=derived_dataset_id,
        report_id=report_id,
        report_template_id=report_template_id,
    )
    return resolved_project_id


# ---------------------------------------------------------------------------
# 一、调度 CRUD、启停与运行台账查询
# ---------------------------------------------------------------------------


async def list_schedules(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
    target_kind: AnalysisScheduleTargetKind | None = None,
    status: AnalysisScheduleStatus | None = None,
) -> dto.ScheduleListResponse:
    """列出当前用户有权查看的分析调度定义。"""
    _require_schedule_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立分析筛选分析调度")
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")

    accessible_projects = await list_accessible_project_ids(db, ctx=ctx)
    stmt = sa.select(AnalysisSchedule).order_by(AnalysisSchedule.updated_at.desc(), AnalysisSchedule.id.asc())
    if project_id is not None:
        stmt = stmt.where(AnalysisSchedule.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisSchedule.project_id.is_(None))
    if target_kind is not None:
        stmt = stmt.where(AnalysisSchedule.target_kind == target_kind.value)
    if status is not None:
        stmt = stmt.where(AnalysisSchedule.status == status.value)

    rows = (await db.scalars(stmt)).all()
    items: list[dto.ScheduleItem] = []
    for row in rows:
        if row.project_id is not None and row.project_id not in accessible_projects:
            continue
        can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
        if not can_read:
            continue
        items.append(_to_schedule_item(row, can_edit=can_edit))
    return dto.ScheduleListResponse(items=items, can_create=has_permission(ctx, ANALYSIS_CANVAS_MANAGE))


async def get_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
) -> dto.ScheduleItem:
    """查看单条分析调度详情（非项目成员或无权查看统一返回 404）。"""
    _require_schedule_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSchedule, schedule_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    return _to_schedule_item(row, can_edit=can_edit)


async def list_schedule_runs(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    limit: int = 50,
) -> dto.ScheduleRunListResponse:
    """查看某条调度的历史运行与幂等交付台账（非项目成员统一返回 404）。"""
    _require_schedule_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    schedule = await db.get(AnalysisSchedule, schedule_id)
    if schedule is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, _can_edit = await _evaluate_schedule_access(ctx, db, schedule)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")

    eff_limit = max(1, min(int(limit), 200))
    runs = (
        await db.scalars(
            sa.select(AnalysisScheduleRun)
            .where(AnalysisScheduleRun.schedule_id == schedule_id)
            .order_by(AnalysisScheduleRun.created_at.desc(), AnalysisScheduleRun.id.desc())
            .limit(eff_limit)
        )
    ).all()
    return dto.ScheduleRunListResponse(
        schedule_id=schedule_id,
        items=[_to_run_item(r) for r in runs],
    )


async def _commit_draft_read_denial_audit(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    run_id: UUID,
    report_id: str,
    reason: str,
    denied_message: str,
) -> None:
    """查看自动报告待复核草稿被拒时，在只读事务外独立写入访问拒绝审计。"""
    actor_account_id = ctx.account_id
    if ctx.is_support_session or actor_account_id is None:
        return
    await db.rollback()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.DENIED,
        denied_reason=denied_message,
        target_type="analysis_schedule_run",
        target_id=run_id,
        detail={
            "report_id": report_id,
            "publish_version": 0,
            "snapshot_sha256": None,
            "reason": reason,
        },
    )
    await db.commit()


async def _verify_viewer_live_access_for_draft(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    schedule: AnalysisSchedule,
    draft: Mapping[str, Any],
) -> None:
    """按当前查看者实时权限、字段等级与行级范围逐来源复核自动报告草稿（严禁越权查看所有者口径明细行）。"""
    if schedule.report_id is not None:
        report = await db.get(AnalysisReport, schedule.report_id)
        if report is not None:
            can_read_rep, _can_edit_rep = await reports_service._evaluate_report_access(ctx, db, report)
            if not can_read_rep:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "您无权访问该自动报告的待复核草稿",
                    detail={"reason": "report_access_revoked"},
                )
    elif schedule.report_template_id is not None:
        template = await db.get(AnalysisReportTemplate, schedule.report_template_id)
        if template is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "自动报告关联的模板已删除，禁止查看待复核草稿",
                detail={"reason": "report_template_missing"},
            )
        can_read_tpl, _ = await report_templates_service.evaluate_template_access(ctx, db, template)
        if not can_read_tpl:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您无权访问该报告模板的待复核草稿",
                detail={"reason": "report_template_access_revoked"},
            )

    ev = draft.get("evidence")
    if not isinstance(ev, Mapping):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "待复核草稿缺少来源权限依据，已拒绝查看",
            detail={"reason": "missing_source_evidence"},
        )
    snap_sources = ev.get("sources")
    if not isinstance(snap_sources, list):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "待复核草稿缺少来源清单，已拒绝查看",
            detail={"reason": "missing_source_evidence"},
        )

    frozen_blocks = draft.get("frozen_blocks") or []
    has_canvas_blocks = any(isinstance(b, Mapping) and b.get("canvas_id") is not None for b in frozen_blocks)
    if has_canvas_blocks and not snap_sources:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "待复核草稿包含画布数据块但缺少来源证据，已拒绝查看",
            detail={"reason": "missing_source_evidence"},
        )

    checked_canvas_ids: set[UUID] = set()
    checked_project_ids: set[UUID] = set()
    if schedule.project_id is not None:
        checked_project_ids.add(schedule.project_id)

    for snap_src in snap_sources:
        if not isinstance(snap_src, Mapping) or not snap_src.get("dataset_id"):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "待复核草稿来源证据损坏，已拒绝查看",
                detail={"reason": "invalid_source_evidence"},
            )
        try:
            ds_id = UUID(str(snap_src["dataset_id"]))
            src_canvas_id = UUID(str(snap_src["canvas_id"])) if snap_src.get("canvas_id") else None
            src_project_id = UUID(str(snap_src["canvas_project_id"])) if snap_src.get("canvas_project_id") else None
        except ValueError:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "待复核草稿来源标识无效，已拒绝查看",
                detail={"reason": "invalid_source_evidence"},
            ) from None

        if src_project_id is not None and src_project_id not in checked_project_ids:
            src_proj = await evaluate_project_access(db, ctx=ctx, project_id=src_project_id)
            if not src_proj.can_read:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "您已失去草稿引用来源所属项目的访问权限，禁止查看",
                    detail={"reason": "source_project_access_revoked"},
                )
            checked_project_ids.add(src_project_id)

        if src_canvas_id is not None and src_canvas_id not in checked_canvas_ids:
            cv = await db.get(AnalysisCanvas, src_canvas_id)
            if cv is not None and not (await canvas_access(ctx, db, cv)).can_view:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "您对草稿关联画布的访问权限已撤销，禁止查看",
                    detail={"reason": "canvas_access_revoked"},
                )
            checked_canvas_ids.add(src_canvas_id)

        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "待复核草稿依赖的来源数据集已失效，禁止查看",
                detail={"reason": "source_unavailable", "dataset_id": str(ds_id)},
            )

        pinned_derived_ver = scope_verify.parse_positive_int(snap_src.get("input_version"))
        is_derived = snap_src.get("kind") == "derived"
        if is_derived and pinned_derived_ver is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "待复核草稿缺少派生来源快照版本依据，禁止查看",
                detail={"reason": "missing_derived_snapshot_version", "dataset_id": str(ds_id)},
            )

        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=src_project_id,
            require_export_operation=False,
            derived_snapshot_version=pinned_derived_ver,
            require_pinned_derived_snapshot=is_derived,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您对草稿依赖来源数据集的实时权限不足或已撤销，禁止查看",
                detail={"reason": denied_reason or "source_permission_revoked", "dataset_id": str(ds_id)},
            )

        snap_field_levels = snap_src.get("field_levels") or {}
        if isinstance(snap_field_levels, Mapping):
            for col, raw_snap_lvl in snap_field_levels.items():
                snap_lvl = FieldPolicyLevel(str(raw_snap_lvl))
                if snap_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, snap_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "待复核草稿包含的字段权限高于您当前授权，禁止查看",
                        detail={"reason": "field_policy_degraded", "dataset_id": str(ds_id)},
                    )

        snap_scope_detail = snap_src.get("row_scope_detail")
        if not isinstance(snap_scope_detail, Mapping) or not scope_verify.is_row_scope_at_least(
            evaluated.row_scope_detail, snap_scope_detail
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "您当前的数据行范围低于草稿口径，无权查看该待复核草稿",
                detail={"reason": "row_scope_narrowed", "dataset_id": str(ds_id)},
            )

        raw_req_ops = snap_src.get("required_operations") or []
        extra_ops = tuple(sorted(str(op) for op in raw_req_ops if str(op) in {"code", "combine"}))
        if extra_ops:
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=src_project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=snap_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "草稿来源所需的代码或组合授权已撤销或收窄，禁止查看",
                    detail={"reason": op_reason or "operation_revoked", "dataset_id": str(ds_id)},
                )

    org_scopes = ev.get("org_match_scopes") or []
    if isinstance(org_scopes, list):
        for org_scope in org_scopes:
            if isinstance(org_scope, Mapping) and org_scope.get("has_org_match"):
                covers_org, _ = await scope_verify.org_match_scope_status(ctx, db, {"org_match_scope": org_scope})
                if not covers_org:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "您的组织匹配可见范围低于草稿口径，禁止查看",
                        detail={"reason": "org_match_scope_narrowed"},
                    )


async def get_schedule_run_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    run_id: UUID,
) -> dto.ScheduleRunDraftResponse:
    """按当前查看者实时权限、字段等级与行级范围逐来源复核后返回完整自动报告待复核草稿（放行与拒绝必审）。"""
    _require_schedule_employee(ctx)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)

    report_id_str = ""
    try:
        if not has_permission(ctx, ANALYSIS_CANVAS_READ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少分析查看权限，禁止访问待复核草稿",
                detail={"reason": "canvas_read_revoked"},
            )
        schedule = await db.get(AnalysisSchedule, schedule_id)
        if schedule is None:
            raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
        can_read, _can_edit = await _evaluate_schedule_access(ctx, db, schedule)
        if not can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")

        run_row = await db.get(AnalysisScheduleRun, run_id)
        if run_row is None or run_row.schedule_id != schedule.id:
            raise AppError(ErrorCode.NOT_FOUND, "调度运行记录不存在")

        draft = run_row.draft_report_snapshot_json
        if not isinstance(draft, Mapping):
            raise AppError(ErrorCode.NOT_FOUND, "该调度运行记录不包含待复核报告草稿")

        report_id_str = str(draft.get("report_id") or schedule.report_id or schedule.report_template_id or "")
        await _verify_viewer_live_access_for_draft(ctx, db, schedule=schedule, draft=draft)

        draft_sha = str(draft.get("draft_sha256")) if draft.get("draft_sha256") is not None else None
        view_draft = dict(draft)
        raw_view_blocks = view_draft.get("frozen_blocks")
        if isinstance(raw_view_blocks, list):
            view_draft["frozen_blocks"] = [
                p2d.normalize_rendered_ai_conclusion_for_view(p2d.RenderedReportBlock.model_validate(blk)).model_dump(
                    mode="json"
                )
                for blk in raw_view_blocks
            ]
        result = dto.ScheduleRunDraftResponse(
            schedule_id=schedule.id,
            run_id=run_row.id,
            status=AnalysisScheduleRunStatus(run_row.status),
            draft_report_snapshot=view_draft,
        )
    except AppError as exc:
        if exc.code is ErrorCode.PERMISSION_DENIED:
            await _commit_draft_read_denial_audit(
                ctx,
                db,
                run_id=run_id,
                report_id=report_id_str,
                reason=str((exc.detail or {}).get("reason") or "permission_denied"),
                denied_message=exc.message,
            )
            await platform.rollback()
        raise

    actor_account_id = ctx.require_human_account_id("待复核草稿仅限本租户员工查看")
    await db.rollback()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=actor_account_id,
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule_run",
        target_id=run_id,
        detail={
            "report_id": report_id_str,
            "publish_version": 0,
            "snapshot_sha256": draft_sha,
            "reason": "schedule_run_draft",
        },
    )
    await db.commit()
    await platform.rollback()
    return result


async def create_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    payload: dto.CreateScheduleRequest,
    clock: UtcClock = utc_now,
) -> dto.ScheduleItem:
    """创建定时或数据更新触发分析调度（强校验项目写权、临时 Excel 红线与 Cron 合法性并写审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    await quotas_service.enforce_analysis_schedule_quota(db, platform, ctx.tenant_id)

    resolved_project_id = await _validate_schedule_target_on_write(
        ctx,
        db,
        requested_project_id=payload.project_id,
        target_kind=payload.target_kind,
        canvas_id=payload.canvas_id,
        derived_dataset_id=payload.derived_dataset_id,
        report_id=payload.report_id,
        report_template_id=payload.report_template_id,
        delivery_config=payload.delivery_config,
    )

    now = read_clock(clock)
    next_run_at: datetime | None = None
    if payload.trigger_kind is AnalysisScheduleTriggerKind.CRON:
        assert payload.cron_expr is not None
        try:
            next_run_at = dto.compute_next_cron_run(payload.cron_expr, timezone=payload.timezone, after=now)
        except ValueError as exc:
            raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc

    row = AnalysisSchedule(
        id=uuid4(),
        project_id=resolved_project_id,
        name=payload.name,
        description=payload.description,
        target_kind=payload.target_kind.value,
        canvas_id=payload.canvas_id,
        derived_dataset_id=payload.derived_dataset_id,
        report_id=payload.report_id,
        report_template_id=payload.report_template_id,
        trigger_kind=payload.trigger_kind.value,
        cron_expr=payload.cron_expr,
        timezone=payload.timezone,
        status=AnalysisScheduleStatus.ACTIVE.value,
        parameters_json=dict(payload.parameters),
        delivery_config_json=dict(payload.delivery_config),
        owner_account_id=account_id,
        owner_employee_id=employee_id,
        next_run_at=next_run_at,
        last_run_at=None,
        last_run_status=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule",
        target_id=row.id,
        detail={
            "schedule_id": str(row.id),
            "operation": "create",
            "target_kind": row.target_kind,
            "status": row.status,
            "name": row.name,
        },
    )
    await db.refresh(row)
    item = _to_schedule_item(row, can_edit=True)
    await db.commit()
    await platform.rollback()
    return item


async def update_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    payload: dto.UpdateScheduleRequest,
    clock: UtcClock = utc_now,
) -> dto.ScheduleItem:
    """更新分析调度定义（乐观锁 expected_version、临时 Excel 复核与 Cron 重算并写审计）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSchedule, schedule_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许修改该分析调度")
    if row.version != payload.expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析调度已变更，请刷新后重试")

    await _assert_no_temp_excel_for_target(
        db,
        target_kind=AnalysisScheduleTargetKind(row.target_kind),
        canvas_id=row.canvas_id,
        derived_dataset_id=row.derived_dataset_id,
        report_id=row.report_id,
        report_template_id=row.report_template_id,
    )

    now = read_clock(clock)
    if payload.name is not None:
        row.name = payload.name
    if payload.description is not None:
        row.description = payload.description
    if payload.timezone is not None:
        row.timezone = payload.timezone
    if payload.parameters is not None:
        row.parameters_json = dict(payload.parameters)
    if payload.delivery_config is not None:
        if row.target_kind == AnalysisScheduleTargetKind.CANVAS_RUN.value and row.canvas_id is not None:
            target_canvas = await db.get(AnalysisCanvas, row.canvas_id)
            if target_canvas is not None:
                _validate_canvas_delivery_config(stored_plan(target_canvas), payload.delivery_config)
        row.delivery_config_json = dict(payload.delivery_config)

    new_trigger = (
        payload.trigger_kind if payload.trigger_kind is not None else AnalysisScheduleTriggerKind(row.trigger_kind)
    )
    new_cron = payload.cron_expr if payload.cron_expr is not None else row.cron_expr
    if new_trigger is AnalysisScheduleTriggerKind.CRON:
        if not new_cron or not new_cron.strip():
            raise AppError(ErrorCode.VALIDATION_FAILED, "定时计划（cron）触发模式必须提供合法的 Cron 表达式")
        try:
            normalized_cron = dto.validate_cron_expr(new_cron)
            row.cron_expr = normalized_cron
            row.next_run_at = (
                dto.compute_next_cron_run(normalized_cron, timezone=row.timezone, after=now)
                if row.status == AnalysisScheduleStatus.ACTIVE.value
                else None
            )
        except ValueError as exc:
            raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
    else:
        if payload.cron_expr is not None and payload.cron_expr.strip():
            raise AppError(ErrorCode.VALIDATION_FAILED, "数据更新触发（on_source_update）模式不支持设置 Cron 表达式")
        row.cron_expr = None
        row.next_run_at = None
    row.trigger_kind = new_trigger.value

    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule",
        target_id=row.id,
        detail={
            "schedule_id": str(row.id),
            "operation": "update",
            "target_kind": row.target_kind,
            "status": row.status,
            "name": row.name,
        },
    )
    await db.refresh(row)
    item = _to_schedule_item(row, can_edit=True)
    await db.commit()
    await platform.rollback()
    return item


async def pause_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    expected_version: int | None = None,
    clock: UtcClock = utc_now,
) -> dto.ScheduleItem:
    """暂停活跃分析调度，清空下一次触发时间并写入审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSchedule, schedule_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许暂停该分析调度")
    if expected_version is not None and row.version != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析调度已变更，请刷新后重试")
    if row.status == AnalysisScheduleStatus.REVOKED.value:
        raise AppError(ErrorCode.VALIDATION_FAILED, "已因撤权阻断的调度不可暂停，请先核验权限后重新启用")

    now = read_clock(clock)
    row.status = AnalysisScheduleStatus.PAUSED.value
    row.next_run_at = None
    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule",
        target_id=row.id,
        detail={
            "schedule_id": str(row.id),
            "operation": "pause",
            "target_kind": row.target_kind,
            "status": row.status,
            "name": row.name,
        },
    )
    await db.refresh(row)
    item = _to_schedule_item(row, can_edit=True)
    await db.commit()
    await platform.rollback()
    return item


async def resume_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    expected_version: int | None = None,
    clock: UtcClock = utc_now,
) -> dto.ScheduleItem:
    """恢复分析调度（复核无临时 Excel 与负责人实时权限全部有效后重算 next_run_at）。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSchedule, schedule_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许恢复该分析调度")
    if expected_version is not None and row.version != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析调度已变更，请刷新后重试")

    await _assert_no_temp_excel_for_target(
        db,
        target_kind=AnalysisScheduleTargetKind(row.target_kind),
        canvas_id=row.canvas_id,
        derived_dataset_id=row.derived_dataset_id,
        report_id=row.report_id,
        report_template_id=row.report_template_id,
    )

    now = read_clock(clock)
    owner_ctx, revoke_reason, revoke_msg = await _verify_schedule_owner_live_access(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        schedule=row,
        now=now,
    )
    if owner_ctx is None:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            revoke_msg or "调度负责人当前缺少执行权限，无法恢复该调度",
            detail={"reason": revoke_reason or "owner_permission_revoked"},
        )

    if row.status != AnalysisScheduleStatus.ACTIVE.value:
        await quotas_service.enforce_analysis_schedule_quota(db, platform, ctx.tenant_id)
    row.status = AnalysisScheduleStatus.ACTIVE.value
    if row.trigger_kind == AnalysisScheduleTriggerKind.CRON.value and row.cron_expr:
        try:
            row.next_run_at = dto.compute_next_cron_run(row.cron_expr, timezone=row.timezone, after=now)
        except ValueError as exc:
            raise AppError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
    else:
        row.next_run_at = None
    row.version += 1
    row.updated_at = now
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule",
        target_id=row.id,
        detail={
            "schedule_id": str(row.id),
            "operation": "resume",
            "target_kind": row.target_kind,
            "status": row.status,
            "name": row.name,
        },
    )
    await db.refresh(row)
    item = _to_schedule_item(row, can_edit=True)
    await db.commit()
    await platform.rollback()
    return item


async def delete_schedule(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    expected_version: int | None = None,
    clock: UtcClock = utc_now,
) -> dto.ScheduleDeleteResponse:
    """删除分析调度及其运行台账并记录审计。"""
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    account_id, employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)

    row = await db.get(AnalysisSchedule, schedule_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, row)
    if not can_read:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    if not can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许删除该分析调度")
    if expected_version is not None and row.version != expected_version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "分析调度已变更，请刷新后重试")

    snap_kind = row.target_kind
    snap_status = row.status
    snap_name = row.name
    await db.delete(row)
    await db.flush()

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=account_id,
        actor_employee_id=employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_schedule",
        target_id=schedule_id,
        detail={
            "schedule_id": str(schedule_id),
            "operation": "delete",
            "target_kind": snap_kind,
            "status": snap_status,
            "name": snap_name,
        },
    )
    await db.commit()
    await platform.rollback()
    return dto.ScheduleDeleteResponse(id=schedule_id)


# ---------------------------------------------------------------------------
# 二、负责人实时权限与上游血缘复核（撤权阻断核心）
# ---------------------------------------------------------------------------


async def _build_live_owner_context(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    owner_account_id: UUID,
    owner_employee_id: UUID,
    now: datetime,
) -> tuple[TenantContext | None, str | None, str | None]:
    """实时核验调度负责人在平台库与租户库中的账号、成员、租户状态与最新授权快照。"""
    tenant_row = (
        await platform.execute(
            sa.select(Tenant, PlatformPlan)
            .outerjoin(PlatformPlan, PlatformPlan.id == Tenant.plan_id)
            .where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if tenant_row is None:
        return None, "tenant_unavailable", "租户不存在或不可用，调度已阻断"
    tenant, plan = tenant_row
    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=tenant.expires_at,
        now=now,
    )
    if not decision.allowed or plan is None:
        return None, "tenant_unavailable", "租户当前不可用，调度已阻断"

    acc_row = (
        await platform.execute(
            sa.select(PlatformAccount, TenantMembership)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == tenant_id) & (TenantMembership.account_id == PlatformAccount.id),
            )
            .where(PlatformAccount.id == owner_account_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if acc_row is None:
        return None, "owner_account_inactive", "调度负责人账号不存在或已失效，调度已阻断"
    account, membership = acc_row
    if account.status is not PlatformAccountStatus.ACTIVE:
        return None, "owner_account_inactive", "调度负责人平台账号已停用，调度已阻断"
    if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
        return None, "owner_membership_revoked", "调度负责人已移出租户或成员资格已停用，调度已阻断"

    emp_exists = await db.scalar(
        sa.select(Employee.id).where(
            Employee.id == owner_employee_id,
            Employee.account_id == owner_account_id,
            Employee.employee_type == EmployeeType.MEMBER.value,
        )
    )
    if emp_exists is None:
        return None, "owner_employee_missing", "调度负责人租户员工档案缺失或已失效，调度已阻断"

    plan_permissions = frozenset(plan.permission_codes or ())
    grants = await load_tenant_grants(
        db,
        tenant_id=tenant_id,
        employee_id=owner_employee_id,
        plan_permissions=plan_permissions,
        cache=None,
        fresh=True,
        now=now,
        platform_session=platform,
    )
    owner_ctx = TenantContext(
        tenant_id=tenant.id,
        tenant_code=tenant.code,
        tenant_name=tenant.name,
        account_id=owner_account_id,
        employee_id=owner_employee_id,
        session_id=None,
        session_version=0,
        plan_permissions=plan_permissions,
        request_id=None,
        grants=grants,
    )
    return owner_ctx, None, None


async def _verify_canvas_sources_live_access(
    owner_ctx: TenantContext,
    db: AsyncSession,
    *,
    canvas: AnalysisCanvas,
    graph: PlanGraph,
    require_export_operation: bool,
) -> tuple[bool, str | None, str | None]:
    """核验单个画布子图下全部上游数据源的实时 run（或 run ∩ export）及 code/combine 权限。"""
    c_access = await canvas_access(owner_ctx, db, canvas)
    if not c_access.can_view:
        return False, "canvas_access_revoked", "调度负责人已失去目标画布的访问权限，调度已阻断"
    if not c_access.can_run:
        return False, "canvas_run_denied", "调度负责人已失去目标画布的运行权限，调度已阻断"
    if require_export_operation and not c_access.can_export:
        return False, "canvas_export_denied", "调度负责人已失去目标画布的导出权限，调度已阻断"
    if canvas.project_id is not None and not c_access.via_internal_share:
        proj = await evaluate_project_access(db, ctx=owner_ctx, project_id=canvas.project_id)
        if not proj.can_read or proj.archived or not proj.can_run:
            return False, "project_access_revoked", "调度负责人已失去画布所属项目的执行权限，调度已阻断"

    try:
        export_service._check_python_confirmed(canvas, graph.plan)
    except AppError:
        return False, "python_confirmation_missing", "目标画布包含未确认的 Python 代码节点，调度已阻断"

    dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
    extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
    for ds_id in dep_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            return False, "source_dataset_missing", "依赖来源数据集已删除或不可用，调度已阻断"
        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            owner_ctx,
            db,
            ds,
            project_id=canvas.project_id,
            require_export_operation=require_export_operation,
        )
        if evaluated is None:
            return (
                False,
                denied_reason or ("source_export_revoked" if require_export_operation else "source_run_revoked"),
                "调度负责人已失去上游来源数据集的实时有效授权，调度已阻断",
            )
        op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
            owner_ctx,
            db,
            ds,
            definition=evaluated.definition,
            project_id=canvas.project_id,
            extra_operations=extra_ops_by_source.get(ds_id, ()),
            baseline_scope_detail=evaluated.row_scope_detail,
            uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
        )
        if not op_ok:
            return (
                False,
                op_reason or "source_operation_revoked",
                "调度负责人已失去上游来源所需的组合或代码授权，调度已阻断",
            )
    return True, None, None


async def _verify_schedule_owner_live_access(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    schedule: AnalysisSchedule,
    now: datetime,
) -> tuple[TenantContext | None, str | None, str | None]:
    """实时全链路复核调度负责人账号、成员、功能权限、项目角色与全部上游数据源授权（含派生血缘与报告 run ∩ export）。"""
    owner_ctx, reason, msg = await _build_live_owner_context(
        db,
        platform,
        tenant_id=tenant_id,
        owner_account_id=schedule.owner_account_id,
        owner_employee_id=schedule.owner_employee_id,
        now=now,
    )
    if owner_ctx is None:
        return None, reason, msg

    if (
        not has_permission(owner_ctx, ANALYSIS_CANVAS_READ)
        or not has_permission(owner_ctx, ANALYSIS_CANVAS_EXECUTE)
        or not has_permission(owner_ctx, ANALYSIS_DATASET_READ)
    ):
        return None, "owner_function_permission_revoked", "调度负责人已失去分析查看或执行权限，调度已阻断"

    if schedule.project_id is not None:
        proj = await evaluate_project_access(db, ctx=owner_ctx, project_id=schedule.project_id)
        if not proj.can_read or proj.archived or not proj.can_run:
            return None, "project_membership_revoked", "调度负责人已移出项目、降权或项目已归档，调度已阻断"

    target_kind = AnalysisScheduleTargetKind(schedule.target_kind)

    if target_kind is AnalysisScheduleTargetKind.CANVAS_RUN:
        if schedule.canvas_id is None:
            return None, "target_missing", "调度目标画布不存在，调度已阻断"
        canvas = await db.get(AnalysisCanvas, schedule.canvas_id)
        if canvas is None:
            return None, "target_canvas_missing", "调度目标画布已删除，调度已阻断"
        try:
            plan = stored_plan(canvas)
            graph = PlanGraph(plan)
            if graph.issues:
                return None, "invalid_canvas_plan", "目标画布计划校验未通过，调度已阻断"
        except AppError:
            return None, "invalid_canvas_plan", "目标画布计划无效，调度已阻断"
        ok, src_reason, src_msg = await _verify_canvas_sources_live_access(
            owner_ctx,
            db,
            canvas=canvas,
            graph=graph,
            require_export_operation=False,
        )
        if not ok:
            return None, src_reason, src_msg
        return owner_ctx, None, None

    if target_kind is AnalysisScheduleTargetKind.DERIVED_REFRESH:
        if not has_permission(owner_ctx, ANALYSIS_DATASET_MANAGE):
            return None, "dataset_manage_permission_revoked", "调度负责人已失去派生数据集管理权限，调度已阻断"
        if schedule.derived_dataset_id is None:
            return None, "target_missing", "调度目标派生数据集不存在，调度已阻断"
        ds = await db.get(AnalysisDataset, schedule.derived_dataset_id)
        if ds is None:
            return None, "derived_dataset_missing", "调度目标派生数据集已删除，调度已阻断"
        if ds.project_id is not None:
            ds_proj = await evaluate_project_access(db, ctx=owner_ctx, project_id=ds.project_id)
            if not ds_proj.can_read or ds_proj.archived or not ds_proj.can_edit_assets:
                return None, "project_membership_revoked", "调度负责人已失去派生数据集所属项目的编辑权限，调度已阻断"
        elif ds.owner_employee_id != owner_ctx.employee_id:
            raw_derived = ds.definition.get("derived") if isinstance(ds.definition, Mapping) else None
            raw_cols = raw_derived.get("columns") if isinstance(raw_derived, Mapping) else None
            ds_cols = list(raw_cols) if isinstance(raw_cols, Mapping) else []
            edit_acc = await evaluate_dataset_access(
                db,
                ctx=owner_ctx,
                dataset=ds,
                target_project_id=None,
                required_operation="edit",
                all_columns=ds_cols,
            )
            if not edit_acc.allowed:
                return (
                    None,
                    "derived_edit_revoked",
                    "调度负责人已失去独立私有派生数据集的所有权或编辑授权，调度已阻断",
                )
        # 复核派生数据集自身及其现有血缘上游权限
        own_eval, own_reason = await scope_verify.evaluate_source_for_export(
            owner_ctx,
            db,
            ds,
            project_id=ds.project_id,
            require_export_operation=False,
        )
        if own_eval is None:
            return (
                None,
                own_reason or "derived_lineage_revoked",
                "调度负责人已失去派生数据集或其上游血缘的实时权限，调度已阻断",
            )
        latest_snap = await db.scalar(
            sa.select(AnalysisDerivedSnapshot)
            .where(AnalysisDerivedSnapshot.dataset_id == ds.id)
            .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
            .limit(1)
        )
        if latest_snap is None or latest_snap.source_canvas_id is None:
            return None, "derived_source_canvas_missing", "派生数据集来源画布已删除，调度已阻断"
        src_canvas = await db.get(AnalysisCanvas, latest_snap.source_canvas_id)
        if src_canvas is None:
            return None, "derived_source_canvas_missing", "派生数据集来源画布已删除，调度已阻断"
        try:
            plan = stored_plan(src_canvas)
            _sub_plan, sub_graph = export_service._extract_target_subplan(plan, latest_snap.source_node_id)
        except AppError:
            return None, "invalid_canvas_plan", "派生数据集来源画布子图无效，调度已阻断"
        ok, src_reason, src_msg = await _verify_canvas_sources_live_access(
            owner_ctx,
            db,
            canvas=src_canvas,
            graph=sub_graph,
            require_export_operation=False,
        )
        if not ok:
            return None, src_reason, src_msg
        return owner_ctx, None, None

    # auto_report: 强制校验报告/模板写权与全部引用画布上游来源的 run ∩ export + code/combine 实时权限
    if not has_permission(owner_ctx, ANALYSIS_CANVAS_MANAGE):
        return None, "canvas_manage_permission_revoked", "调度负责人已失去报告管理权限，调度已阻断"

    if schedule.report_id is not None:
        report = await db.get(AnalysisReport, schedule.report_id)
        if report is None:
            return None, "report_missing", "调度目标分析报告已删除，调度已阻断"
        rep_caps = await reports_service.evaluate_report_capabilities(owner_ctx, db, report)
        if not rep_caps.can_view or not rep_caps.can_edit or not rep_caps.can_run or not rep_caps.can_export:
            return None, "report_access_revoked", "调度负责人已失去自动定期报告的访问、运行、编辑或导出权限，调度已阻断"
        raw_blocks_src = report.blocks_json or []
        img_obj_type = report_assets.REPORT_IMAGE_OBJECT_TYPE
        img_obj_id = str(report.id)
    elif schedule.report_template_id is not None:
        template = await db.get(AnalysisReportTemplate, schedule.report_template_id)
        if template is None:
            return None, "report_template_missing", "调度目标报告模板已删除，调度已阻断"
        can_read_tpl, _ = await report_templates_service.evaluate_template_access(owner_ctx, db, template)
        if not can_read_tpl:
            return (
                None,
                "report_template_access_revoked",
                "调度负责人已失去自动定期报告模板或所引画布/数据源的实时权限，调度已阻断",
            )
        if template.project_id is not None:
            tpl_proj = await evaluate_project_access(db, ctx=owner_ctx, project_id=template.project_id)
            if not tpl_proj.can_read or tpl_proj.archived or not tpl_proj.can_edit_assets:
                return None, "project_membership_revoked", "调度负责人已失去报告模板所属项目的编辑权限，调度已阻断"
        raw_blocks_src = template.blocks_json or []
        img_obj_type = report_assets.REPORT_TEMPLATE_OBJECT_TYPE
        img_obj_id = str(template.id)
    else:
        return None, "target_missing", "调度目标分析报告或模板不存在，调度已阻断"

    blocks = [p2d.ReportBlock.model_validate(item) for item in raw_blocks_src]
    img_ids = report_assets.extract_blocks_image_ids(blocks)
    if img_ids:
        sf_map = await files_service.get_stored_files_by_ids(db, img_ids)
        for fid in img_ids:
            sf = sf_map.get(fid)
            if (
                sf is None
                or sf.status != FileStatus.BOUND.value
                or sf.bound_object_type != img_obj_type
                or sf.bound_object_id != img_obj_id
                or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
            ):
                return None, "report_image_unavailable", "自动报告引用的受控图片归属校验失败或已失效，调度已阻断"

    for block in blocks:
        if block.block_type in {"text", "image"} or (block.block_type == "ai_conclusion" and block.canvas_id is None):
            continue
        if block.canvas_id is None or block.node_id is None:
            return None, "invalid_report_block", "自动报告块缺少关联画布或目标节点，调度已阻断"
        canvas = await db.get(AnalysisCanvas, block.canvas_id)
        if canvas is None:
            return None, "report_canvas_missing", "自动报告引用的画布已删除，调度已阻断"
        try:
            plan = stored_plan(canvas)
            _sub_plan, sub_graph = export_service._extract_target_subplan(plan, block.node_id)
        except AppError:
            return None, "invalid_canvas_plan", "自动报告引用的画布子图无效，调度已阻断"
        ok, src_reason, src_msg = await _verify_canvas_sources_live_access(
            owner_ctx,
            db,
            canvas=canvas,
            graph=sub_graph,
            require_export_operation=True,
        )
        if not ok:
            return None, src_reason, src_msg
    return owner_ctx, None, None


# ---------------------------------------------------------------------------
# 三、三类目标执行引擎（canvas_run / derived_refresh / auto_report）
# ---------------------------------------------------------------------------


class _ScheduleRevokedInTxError(Exception):
    """派生刷新单事务提交前检测到撤权时抛出，促使派生快照、文件与发件箱整体回滚后再落账 blocked_revoked。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _ScheduleAlreadyDeliveredInTxError(Exception):
    """派生刷新提交前检测到运行台账已交付时抛出，回滚冗余刷新并幂等返回已有台账。"""

    def __init__(self, item: dto.ScheduleRunItem) -> None:
        super().__init__("already_delivered")
        self.item = item


def _run_last_activity_at(run_row: AnalysisScheduleRun) -> datetime:
    """返回运行台账的最近活跃时间（优先采纳最近续约心跳，防误杀仍在运行的合法长任务）。"""
    ref_time = run_row.started_at or run_row.created_at
    raw_summary = run_row.result_summary_json
    if isinstance(raw_summary, Mapping):
        raw_hb = raw_summary.get("heartbeat_at")
        if isinstance(raw_hb, str) and raw_hb.strip():
            with contextlib.suppress(ValueError):
                parsed_hb = datetime.fromisoformat(raw_hb.strip())
                if parsed_hb.tzinfo is None:
                    parsed_hb = parsed_hb.replace(tzinfo=UTC)
                if parsed_hb > ref_time:
                    return parsed_hb
    return ref_time


def _is_stale_running_run(
    run_row: AnalysisScheduleRun,
    *,
    now: datetime,
    stale_running_timeout_seconds: int,
) -> bool:
    """判定处于 running 状态且心跳停滞超时的运行（疑似进程崩溃中断）是否可回收或接管恢复。"""
    if run_row.status != AnalysisScheduleRunStatus.RUNNING.value or run_row.delivered_at is not None:
        return False
    if stale_running_timeout_seconds <= 0:
        return True
    last_activity = _run_last_activity_at(run_row)
    return (now - last_activity).total_seconds() >= stale_running_timeout_seconds


def _is_same_attempt_finalized(live_run: AnalysisScheduleRun, *, claimed_attempt: int) -> bool:
    """判断运行台账是否由本次执行尝试完成落账（含 pending_review 与 blocked_revoked），防误标 deduplicated。"""
    return int(live_run.attempt_count) == claimed_attempt and (
        live_run.delivered_at is not None or live_run.status in _TERMINAL_OR_HOLDING_STATUSES
    )


def _extract_async_engine_from_session(db: AsyncSession) -> AsyncEngine | None:
    bind = getattr(db, "bind", None)
    if isinstance(bind, AsyncEngine):
        return bind
    nested_engine = getattr(bind, "engine", None)
    if isinstance(nested_engine, AsyncEngine):
        return nested_engine
    return None


async def _heartbeat_schedule_run_loop(
    engine: AsyncEngine,
    *,
    run_id: UUID,
    claimed_attempt: int,
    interval_seconds: float,
    stop_event: asyncio.Event,
    clock: UtcClock,
) -> None:
    """后台独立短事务续约运行心跳（带 running + attempt_count 防重入令牌过滤，绝不干扰主事务）。"""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
            break
        except TimeoutError:
            pass
        hb_iso = read_clock(clock).isoformat()
        try:
            async with engine.begin() as conn:
                res = await conn.execute(
                    sa.text(
                        "UPDATE analysis_schedule_runs "
                        "SET result_summary_json = jsonb_set("
                        "    COALESCE(result_summary_json, '{}'::jsonb), "
                        "    '{heartbeat_at}', "
                        "    to_jsonb(CAST(:hb AS text)), "
                        "    true"
                        ") "
                        "WHERE id = :run_id AND status = 'running' AND attempt_count = :claimed_attempt"
                    ),
                    {"hb": hb_iso, "run_id": run_id, "claimed_attempt": claimed_attempt},
                )
                if res.rowcount == 0:
                    break
        except Exception as hb_exc:
            logger.warning(
                "分析调度运行心跳续约失败",
                extra={"run_id": str(run_id), "error_type": type(hb_exc).__name__},
            )


@dataclass(frozen=True, slots=True)
class _TargetExecutionOutcome:
    """目标执行阶段产出（在最终写台账前返回，确保交付和落账受写前复核保护）。"""

    result_summary: dict[str, Any]
    draft_report_snapshot: dict[str, Any] | None = None
    requires_human_review: bool = False


async def _run_canvas_target(
    owner_ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_canvas_id: UUID,
    parameters: dict[str, Scalar],
    delivery_config: Mapping[str, Any],
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> _TargetExecutionOutcome:
    """在只读快照中加载目标画布并经隔离进程执行，仅返回脱敏摘要（不含敏感业务行）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    owner_ctx = await align_read_grants_to_snapshot(owner_ctx, db, platform_session=platform)

    canvas = await db.get(AnalysisCanvas, schedule_canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "调度目标画布不存在")
    if _canvas_contains_temp_excel(canvas):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "目标画布包含未持久化临时表格（Excel）节点，禁止后台调度执行",
            detail={"reason": "schedule_temp_excel_forbidden", "canvas_id": str(canvas.id)},
        )

    plan = stored_plan(canvas)
    full_graph = PlanGraph(plan)
    if full_graph.issues:
        raise AppError(ErrorCode.VALIDATION_FAILED, "目标画布计划校验失败")

    configured_node = delivery_config.get("node_id")
    configured_port = delivery_config.get("port")
    target_specs: list[tuple[str, str, Plan, PlanGraph, Any]] = []

    if isinstance(configured_node, str) and configured_node.strip():
        target_node_id = configured_node.strip()
        sub_plan, graph = export_service._extract_target_subplan(plan, target_node_id)
        target_node = next((n for n in graph.order if n.id == target_node_id), None)
        if target_node is None or not target_node.info.outputs:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标画布缺少可执行输出节点")
        if isinstance(configured_port, str) and configured_port.strip():
            target_port = configured_port.strip()
        else:
            target_port = target_node.info.outputs[0].name
        if target_port not in {p.name for p in target_node.info.outputs}:
            raise AppError(ErrorCode.VALIDATION_FAILED, "目标画布输出端口不存在")
        target_specs.append((target_node_id, target_port, sub_plan, graph, target_node))
    else:
        nodes_with_outgoing = {edge.source for edge in plan.edges}
        terminal_nodes = [
            node for node in full_graph.order if node.id not in nodes_with_outgoing and bool(node.info.outputs)
        ]
        if not terminal_nodes:
            fallback_node = full_graph.order[-1]
            if not fallback_node.info.outputs:
                raise AppError(ErrorCode.VALIDATION_FAILED, "目标画布缺少可执行输出节点")
            terminal_nodes = [fallback_node]
        for term_node in terminal_nodes:
            sub_plan, graph = export_service._extract_target_subplan(plan, term_node.id)
            target_specs.extend(
                (term_node.id, out_port.name, sub_plan, graph, term_node) for out_port in term_node.info.outputs
            )

    executed_node_ids = sorted({node.id for _nid, _port, _sp, g, _tn in target_specs for node in g.order})
    dep_ids = sorted(
        {
            node.config.dataset_id
            for _nid, _port, _sp, g, _tn in target_specs
            for node in g.order
            if isinstance(node, DatasetNode)
        }
    )
    policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
    source_versions: list[dict[str, Any]] = []
    for ds_id in dep_ids:
        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集已失效")
        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            owner_ctx,
            db,
            ds,
            project_id=canvas.project_id,
            require_export_operation=False,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "画布依赖来源数据集授权不足",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "run_denied"},
            )
        policy_overrides[ds_id] = evaluated.policy_access
        source_versions.append(
            {
                "dataset_id": str(evaluated.dataset_id),
                "name": evaluated.dataset_name,
                "kind": evaluated.definition.kind,
                "version": evaluated.dataset_version,
                "input_version": (
                    evaluated.definition.file.input_version
                    if evaluated.definition.file
                    else (evaluated.definition.derived.snapshot_version if evaluated.definition.derived else None)
                ),
            }
        )

    parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
    reports_service._validate_block_parameter_types(
        parameters_declared,
        parameters,
        canvas_name=canvas.name,
        block_id="canvas_schedule",
    )
    canvas_id_val = canvas.id
    canvas_version_val = canvas.version
    canvas_project_id = canvas.project_id
    canvas_is_recipe = canvas.is_recipe
    node_count = len(executed_node_ids)

    executed_targets: list[dict[str, Any]] = []
    for target_node_id, target_port, sub_plan, _graph, target_node in target_specs:
        order_sensitive = isinstance(target_node, SortNode)
        target_state, visible_frame = await export_service._execute_target_node_full(
            owner_ctx,
            db,
            platform,
            plan=sub_plan,
            parameters=parameters_declared,
            parameter_values=dict(parameters),
            node_id=target_node_id,
            port=target_port,
            run_id=uuid4(),
            canvas_id=canvas_id_val,
            canvas_version=canvas_version_val,
            project_id=canvas_project_id,
            recipe=canvas_is_recipe,
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides=policy_overrides,
        )
        branch_suppressed = target_state.hidden
        branch_sha256, _metric_summary = export_service.compute_canonical_result_digest(
            visible_frame,
            suppressed=branch_suppressed,
            order_sensitive=order_sensitive,
        )
        executed_targets.append(
            {
                "node_id": target_node_id,
                "port": target_port,
                "row_count": 0 if branch_suppressed else visible_frame.height,
                "column_count": len(visible_frame.columns),
                "suppressed": branch_suppressed,
                "result_sha256": branch_sha256,
            }
        )

    primary_target = executed_targets[-1]
    any_suppressed = any(bool(item["suppressed"]) for item in executed_targets)
    total_row_count = sum(int(item["row_count"]) for item in executed_targets)
    if len(executed_targets) == 1:
        combined_sha256 = str(primary_target["result_sha256"])
    else:
        combined_sha256 = digest(
            json.dumps(executed_targets, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )

    return _TargetExecutionOutcome(
        result_summary={
            "target_kind": AnalysisScheduleTargetKind.CANVAS_RUN.value,
            "canvas_id": str(canvas_id_val),
            "canvas_version": canvas_version_val,
            "node_id": primary_target["node_id"],
            "port": primary_target["port"],
            "node_count": node_count,
            "executed_node_ids": executed_node_ids,
            "executed_targets": executed_targets,
            "row_count": total_row_count,
            "column_count": primary_target["column_count"],
            "suppressed": any_suppressed,
            "result_sha256": combined_sha256,
            "source_versions": source_versions,
            "delivery_count": 1,
        },
        draft_report_snapshot=None,
        requires_human_review=False,
    )


async def _run_derived_refresh_target(
    owner_ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    derived_dataset_id: UUID,
    run_id: UUID,
    parameters: dict[str, Scalar],
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    before_commit_in_tx: Callable[[AsyncSession, p2a.DerivedDatasetChange], Awaitable[None]] | None = None,
) -> _TargetExecutionOutcome:
    """触发显式派生数据集全量重算并追加新快照版本（复用 derived_service 并支持单事务原子落账）。"""
    ds = await db.get(AnalysisDataset, derived_dataset_id)
    if ds is None:
        raise AppError(ErrorCode.NOT_FOUND, "调度目标派生数据集不存在")
    expected_ver = ds.version
    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()

    refreshed = await derived_service.refresh_derived_dataset(
        owner_ctx,
        db,
        platform,
        dataset_id=derived_dataset_id,
        payload=p2a.DerivedDatasetRefresh(
            expected_version=expected_ver,
            run_id=uuid4(),
            parameters=dict(parameters) if parameters else None,
        ),
        box=box,
        settings=settings,
        clock=clock,
        before_commit_in_tx=before_commit_in_tx,
    )
    return _TargetExecutionOutcome(
        result_summary={
            "target_kind": AnalysisScheduleTargetKind.DERIVED_REFRESH.value,
            "dataset_id": str(refreshed.id),
            "dataset_version": refreshed.version,
            "snapshot_id": str(refreshed.snapshot_id),
            "snapshot_version": refreshed.snapshot_version,
            "source_canvas_id": str(refreshed.source_canvas_id),
            "source_canvas_version": refreshed.source_canvas_version,
            "row_count": refreshed.row_count,
            "source_sha256": refreshed.source_sha256,
            "delivery_count": 1,
        },
        draft_report_snapshot=None,
        requires_human_review=False,
    )


async def _run_auto_report_draft_target(
    owner_ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    run_id: UUID,
    report_id: UUID | None,
    report_template_id: UUID | None = None,
    parameters: dict[str, Scalar],
    delivery_config: Mapping[str, Any],
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> _TargetExecutionOutcome:
    """生成自动定期报告待复核草稿（支持绑定已有报告或可复用报告模板；Q46 严禁自动对外发布）。"""
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    owner_ctx = await align_read_grants_to_snapshot(owner_ctx, db, platform_session=platform)

    report_id_val: UUID | None = None
    report_version_val: int | None = None
    template_id_val: UUID | None = None
    template_version_val: int | None = None
    report_project_id: UUID | None = None
    report_title: str
    brand_override_json: Mapping[str, Any] | None = None
    img_object_type: str
    img_object_id: str

    if report_id is not None:
        report = await db.get(AnalysisReport, report_id)
        if report is None:
            raise AppError(ErrorCode.NOT_FOUND, "调度目标分析报告不存在")
        report_id_val = report.id
        report_project_id = report.project_id
        report_title = report.title
        report_version_val = report.version
        raw_blocks_list = report.blocks_json or []
        img_object_type = report_assets.REPORT_IMAGE_OBJECT_TYPE
        img_object_id = str(report.id)
    elif report_template_id is not None:
        template = await db.get(AnalysisReportTemplate, report_template_id)
        if template is None:
            raise AppError(ErrorCode.NOT_FOUND, "调度目标报告模板不存在")
        template_id_val = template.id
        template_version_val = template.version
        report_project_id = template.project_id
        report_title = template.name
        raw_blocks_list = template.blocks_json or []
        brand_override_json = template.brand_style_json if isinstance(template.brand_style_json, Mapping) else None
        img_object_type = report_assets.REPORT_TEMPLATE_OBJECT_TYPE
        img_object_id = str(template.id)
    else:
        raise AppError(ErrorCode.VALIDATION_FAILED, "自动定期报告调度缺少关联报告或模板")

    blocks = [p2d.ReportBlock.model_validate(item) for item in raw_blocks_list]

    draft_brand_style = await report_assets.load_effective_brand_style(db, override_json=brand_override_json)
    brand_style_evidence: dict[str, Any] | None = None
    if draft_brand_style is not None:
        brand_style_evidence = draft_brand_style.model_dump(mode="json")
        if draft_brand_style.logo_file_id is not None:
            logo_sf = await files_service.get_stored_file_by_id(db, draft_brand_style.logo_file_id)
            if (
                logo_sf is None
                or logo_sf.status != FileStatus.BOUND.value
                or logo_sf.bound_object_type != report_assets.REPORT_BRAND_OBJECT_TYPE
                or logo_sf.bound_object_id != report_assets.REPORT_BRAND_OBJECT_ID
            ):
                brand_style_evidence["logo_file_id"] = None
            else:
                await files_service.verify_and_resolve_bound_file_path(
                    db,
                    tenant_id=owner_ctx.tenant_id,
                    file_id=logo_sf.id,
                    object_type=report_assets.REPORT_BRAND_OBJECT_TYPE,
                    object_id=report_assets.REPORT_BRAND_OBJECT_ID,
                    storage_root=settings.file_storage_root,
                )
                brand_style_evidence["logo_sha256"] = logo_sf.sha256
                brand_style_evidence["logo_mime_type"] = logo_sf.mime_type

    draft_image_ids = report_assets.extract_blocks_image_ids(blocks)
    frozen_images_evidence: list[dict[str, Any]] = []
    if draft_image_ids:
        sf_map = await files_service.get_stored_files_by_ids(db, draft_image_ids)
        for img_id in draft_image_ids:
            sf = sf_map.get(img_id)
            if (
                sf is None
                or sf.status != FileStatus.BOUND.value
                or sf.bound_object_type != img_object_type
                or sf.bound_object_id != img_object_id
                or sf.extension.lower() not in files_service.INLINE_IMAGE_EXTENSIONS
            ):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "自动报告引用的受控图片不存在或绑定状态异常，无法生成待复核草稿",
                    detail={"file_id": str(img_id), "reason": "report_image_unavailable"},
                )
            await files_service.verify_and_resolve_bound_file_path(
                db,
                tenant_id=owner_ctx.tenant_id,
                file_id=sf.id,
                object_type=img_object_type,
                object_id=img_object_id,
                storage_root=settings.file_storage_root,
            )
            frozen_images_evidence.append(
                {
                    "file_id": str(sf.id),
                    "original_name": sf.original_name,
                    "mime_type": sf.mime_type,
                    "size_bytes": int(sf.size_bytes),
                    "sha256": sf.sha256,
                    "retention_policy": "bound_until_report_delete",
                }
            )

    prepared_tasks: dict[str, reports_service._PreparedReportBlockTask] = {}
    canvas_params_by_id: dict[UUID, tuple[str, list[Parameter]]] = {}
    canvas_meta: dict[str, dict[str, Any]] = {}
    canvas_versions_map: dict[UUID, int] = {}
    all_sub_plans: list[Plan] = []
    source_evidence_entries: list[dict[str, Any]] = []
    seen_source_keys: set[tuple[UUID, UUID]] = set()
    org_match_scopes: list[dict[str, Any]] = []

    for block in blocks:
        if block.block_type in {"text", "image"}:
            continue
        if block.block_type == "ai_conclusion" and block.canvas_id is None:
            if p2d.ai_conclusion_requires_binding(block):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "自动定期报告包含未绑定画布节点的事实/统计发现或数值断言 AI 结论块，"
                    "禁止生成草稿；请先绑定计算节点或改用文本块",
                    detail={"block_id": block.block_id, "reason": "ai_conclusion_missing_evidence_binding"},
                )
            continue
        if block.canvas_id is None or block.node_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "自动定期报告数据块缺少画布或节点引用")

        canvas = await db.get(AnalysisCanvas, block.canvas_id)
        if canvas is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "自动定期报告引用的画布已删除")
        if _canvas_contains_temp_excel(canvas):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "自动定期报告引用的画布包含未持久化临时表格，禁止调度生成",
                detail={"reason": "schedule_temp_excel_forbidden", "canvas_id": str(canvas.id)},
            )

        plan = stored_plan(canvas)
        sub_plan, graph = export_service._extract_target_subplan(plan, block.node_id)
        export_service._check_python_confirmed(canvas, sub_plan)
        target_node = next((n for n in graph.order if n.id == block.node_id), None)
        if target_node is None or block.port not in {p.name for p in target_node.info.outputs}:
            raise AppError(ErrorCode.VALIDATION_FAILED, "自动定期报告块引用的节点或输出端口无效")

        dep_ids = sorted({node.config.dataset_id for node in graph.order if isinstance(node, DatasetNode)})
        extra_ops_by_source = export_service._required_extra_operations_by_source(graph)
        evaluated_sources: list[scope_verify.EvaluatedSource] = []
        policy_overrides: dict[UUID, EffectiveDatasetAccess] = {}
        block_source_versions: list[dict[str, Any]] = []

        for ds_id in dep_ids:
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "自动定期报告依赖的数据集不存在")
            evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
                owner_ctx,
                db,
                ds,
                project_id=canvas.project_id,
                require_export_operation=True,
            )
            if evaluated is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "缺少依赖来源数据集的导出权限（run ∩ export），无法生成自动报告草稿",
                    detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
                )
            extra_ops = extra_ops_by_source.get(ds_id, ())
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                owner_ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=canvas.project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=evaluated.row_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "依赖来源数据集缺少组合或代码授权，无法生成自动报告草稿",
                    detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_denied"},
                )

            evaluated_sources.append(evaluated)
            policy_overrides[ds_id] = evaluated.policy_access
            input_ver = (
                evaluated.definition.file.input_version
                if evaluated.definition.file
                else (evaluated.definition.derived.snapshot_version if evaluated.definition.derived else None)
            )
            block_source_versions.append(
                {
                    "dataset_id": str(evaluated.dataset_id),
                    "name": evaluated.dataset_name,
                    "kind": evaluated.definition.kind,
                    "version": evaluated.dataset_version,
                    "input_version": input_ver,
                }
            )
            source_key = (canvas.id, ds_id)
            req_ops = sorted({"run", "export", *extra_ops})
            if source_key not in seen_source_keys:
                seen_source_keys.add(source_key)
                source_evidence_entries.append(
                    {
                        "canvas_id": str(canvas.id),
                        "canvas_version": canvas.version,
                        "canvas_project_id": str(canvas.project_id) if canvas.project_id else None,
                        "dataset_id": str(evaluated.dataset_id),
                        "dataset_name": evaluated.dataset_name,
                        "kind": evaluated.definition.kind,
                        "dataset_version": evaluated.dataset_version,
                        "input_version": input_ver,
                        "active_batch_sha256s": list(evaluated.active_batch_sha256s),
                        "declared_columns": sorted(all_columns_for_definition(evaluated.definition)),
                        "row_scope_mode": evaluated.policy_access.row_scope_mode.value,
                        "row_scope_signature": evaluated.row_scope_signature,
                        "row_scope_detail": evaluated.row_scope_detail,
                        "required_operations": req_ops,
                        "field_levels": {col: lvl.value for col, lvl in evaluated.field_levels.items()},
                    }
                )
            else:
                for entry in source_evidence_entries:
                    if entry["canvas_id"] == str(canvas.id) and entry["dataset_id"] == str(ds_id):
                        entry["required_operations"] = sorted(set(entry["required_operations"]) | set(req_ops))
                        break

        org_scope = await capture_org_match_scope(
            owner_ctx,
            db,
            graph,
            execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
        )
        if org_scope.get("has_org_match"):
            org_match_scopes.append({"block_id": block.block_id, "canvas_id": str(canvas.id), **org_scope})

        canvas_versions_map[canvas.id] = canvas.version
        canvas_meta[str(canvas.id)] = {
            "canvas_id": str(canvas.id),
            "name": canvas.name,
            "version": canvas.version,
            "project_id": str(canvas.project_id) if canvas.project_id else None,
            "is_recipe": canvas.is_recipe,
            "plan_sha256": digest(plan.model_dump_json()),
        }
        all_sub_plans.append(sub_plan)
        parameters_declared = [Parameter.model_validate(p) for p in (canvas.parameters or [])]
        canvas_params_by_id[canvas.id] = (canvas.name, parameters_declared)
        merged_params = reports_service._select_block_parameters(
            sub_plan, parameters_declared, block.parameters, parameters
        )
        prepared_tasks[block.block_id] = reports_service._PreparedReportBlockTask(
            block=block,
            canvas_id=canvas.id,
            canvas_name=canvas.name,
            canvas_version=canvas.version,
            canvas_project_id=canvas.project_id,
            canvas_is_recipe=canvas.is_recipe,
            sub_plan=sub_plan,
            plan_sha256=digest(sub_plan.model_dump_json()),
            order_sensitive=isinstance(target_node, SortNode),
            parameters_declared=parameters_declared,
            parameter_values=merged_params,
            policy_overrides=policy_overrides,
            source_versions=block_source_versions,
            evaluated_sources=evaluated_sources,
            extra_ops_by_source=extra_ops_by_source,
            org_match_scope=org_scope,
        )

    param_conflicts = reports_service._detect_parameter_kind_conflicts(canvas_params_by_id)
    reports_service._assert_no_conflicting_runtime_parameters(runtime_values=parameters, conflicts=param_conflicts)
    for task in prepared_tasks.values():
        reports_service._validate_block_parameter_types(
            task.parameters_declared,
            task.parameter_values,
            canvas_name=task.canvas_name,
            block_id=task.block.block_id,
        )

    config = get_active_config_store()
    business_rules = await reports_service._collect_business_rule_versions(
        db,
        canvas_versions_map=canvas_versions_map,
        plans=all_sub_plans,
    )
    rule_versions_snapshot: dict[str, Any] = {
        "auth_policy_revision": owner_ctx.grants.policy_version,
        "platform_config_version": config.platform_version,
        "tenant_config_version": config.tenant_version(owner_ctx.tenant_id),
        "min_group_size": analysis_limits(owner_ctx).threshold,
        **business_rules,
    }

    frozen_blocks: list[p2d.RenderedReportBlock] = []
    block_summaries: list[dict[str, Any]] = []
    block_run_ids: dict[str, str] = {}
    block_parameters: dict[str, dict[str, Scalar]] = {}
    for block in blocks:
        if block.block_type == "text":
            rendered = p2d.RenderedReportBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                title=block.title,
                status="ok",
                content=block.content,
                conclusion_category=block.conclusion_category,
                evidence_note=block.evidence_note,
            )
            frozen_blocks.append(rendered)
            block_summaries.append(
                {
                    "block_id": block.block_id,
                    "block_type": block.block_type,
                    "title": block.title,
                    "status": "ok",
                    "row_count": 0,
                    "suppressed": False,
                }
            )
            continue
        if block.block_type == "image":
            rendered = p2d.RenderedReportBlock(
                block_id=block.block_id,
                block_type=block.block_type,
                title=block.title,
                status="ok",
                image_file_id=block.image_file_id,
                image_alt=block.image_alt,
                image_caption=block.image_caption,
                evidence_note=block.evidence_note,
            )
            frozen_blocks.append(rendered)
            block_summaries.append(
                {
                    "block_id": block.block_id,
                    "block_type": block.block_type,
                    "title": block.title,
                    "status": "ok",
                    "row_count": 0,
                    "suppressed": False,
                }
            )
            continue
        if block.block_type == "ai_conclusion" and block.canvas_id is None:
            rendered = reports_service._render_unbound_ai_conclusion_block(block)
            frozen_blocks.append(rendered)
            block_summaries.append(
                {
                    "block_id": block.block_id,
                    "block_type": block.block_type,
                    "title": block.title,
                    "status": rendered.status,
                    "row_count": 0,
                    "suppressed": False,
                }
            )
            continue

        task = prepared_tasks[block.block_id]
        assert block.node_id is not None
        block_run_id = uuid4()
        target_state, visible_frame = await export_service._execute_target_node_full(
            owner_ctx,
            db,
            platform,
            plan=task.sub_plan,
            parameters=task.parameters_declared,
            parameter_values=task.parameter_values,
            node_id=block.node_id,
            port=block.port,
            run_id=block_run_id,
            canvas_id=task.canvas_id,
            canvas_version=task.canvas_version,
            project_id=task.canvas_project_id,
            recipe=task.canvas_is_recipe,
            box=box,
            settings=settings,
            clock=clock,
            policy_overrides=task.policy_overrides,
        )
        block_run_ids[block.block_id] = str(block_run_id)
        block_parameters[block.block_id] = dict(task.parameter_values)
        rendered = reports_service._build_executed_report_block(
            block=block,
            task=task,
            run_id=block_run_id,
            target_state=target_state,
            visible_frame=visible_frame,
        )
        frozen_blocks.append(rendered)
        block_summaries.append(
            {
                "block_id": block.block_id,
                "block_type": block.block_type,
                "title": block.title,
                "status": rendered.status,
                "canvas_id": str(task.canvas_id),
                "canvas_version": task.canvas_version,
                "node_id": block.node_id,
                "port": block.port,
                "row_count": rendered.row_count,
                "suppressed": rendered.suppressed,
                "result_sha256": rendered.result_sha256,
                "source_versions": task.source_versions,
            }
        )

    generated_at = read_clock(clock)
    frozen_blocks_json = [blk.model_dump(mode="json") for blk in frozen_blocks]
    raw_publish_note = delivery_config.get("publish_note")
    publish_note = _sanitize_text(str(raw_publish_note), max_len=255) if raw_publish_note else None
    evidence_payload: dict[str, Any] = {
        "schema_version": 1,
        "report_id": str(report_id_val) if report_id_val is not None else None,
        "report_version": report_version_val,
        "report_template_id": str(template_id_val) if template_id_val is not None else None,
        "template_version": template_version_val,
        "project_id": str(report_project_id) if report_project_id else None,
        "parameter_values": dict(parameters),
        "block_parameters": block_parameters,
        "block_run_ids": block_run_ids,
        "canvases": canvas_meta,
        "sources": source_evidence_entries,
        "images": frozen_images_evidence,
        "brand_style": brand_style_evidence,
        "rule_versions": rule_versions_snapshot,
        "org_match_scopes": org_match_scopes,
        "schedule_id": str(schedule_id),
        "schedule_run_id": str(run_id),
        "generated_at": generated_at.isoformat(),
    }
    draft_digest_payload = {
        "report_id": str(report_id_val) if report_id_val is not None else None,
        "report_version": report_version_val,
        "report_template_id": str(template_id_val) if template_id_val is not None else None,
        "template_version": template_version_val,
        "title": report_title,
        "block_summaries": block_summaries,
        "evidence": evidence_payload,
    }
    draft_sha256 = hashlib.sha256(
        json.dumps(draft_digest_payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).hexdigest()

    draft_snapshot: dict[str, Any] = {
        "schema_version": 1,
        "report_id": str(report_id_val) if report_id_val is not None else None,
        "report_version": report_version_val,
        "report_template_id": str(template_id_val) if template_id_val is not None else None,
        "template_version": template_version_val,
        "title": report_title,
        "publish_note": publish_note,
        "brand_style": brand_style_evidence,
        "generated_at": generated_at.isoformat(),
        "generated_by_employee_id": str(owner_ctx.employee_id),
        "draft_sha256": draft_sha256,
        "block_summaries": block_summaries,
        "source_versions": [
            {
                "dataset_id": entry["dataset_id"],
                "dataset_name": entry["dataset_name"],
                "kind": entry["kind"],
                "dataset_version": entry["dataset_version"],
                "input_version": entry["input_version"],
            }
            for entry in source_evidence_entries
        ],
        "frozen_blocks": frozen_blocks_json,
        "evidence": evidence_payload,
    }

    return _TargetExecutionOutcome(
        result_summary={
            "target_kind": AnalysisScheduleTargetKind.AUTO_REPORT.value,
            "report_id": str(report_id_val) if report_id_val is not None else None,
            "report_version": report_version_val,
            "report_template_id": str(template_id_val) if template_id_val is not None else None,
            "template_version": template_version_val,
            "block_count": len(block_summaries),
            "draft_sha256": draft_sha256,
            "pending_review": True,
            "delivery_count": 0,
        },
        draft_report_snapshot=draft_snapshot,
        requires_human_review=True,
    )


# ---------------------------------------------------------------------------
# 四、调度触发与核心执行（实时权限复核、幂等交付台账、发件箱投递）
# ---------------------------------------------------------------------------


async def _write_schedule_run_audit(
    db: AsyncSession,
    *,
    actor_ctx: TenantContext | None,
    schedule_id: UUID,
    run_id: UUID,
    idempotency_key: str,
    status: str,
    outcome: TenantAuditOutcome,
    reason: str | None = None,
    denied_reason: str | None = None,
) -> None:
    if (
        actor_ctx is not None
        and not actor_ctx.is_service_account
        and not actor_ctx.is_support_session
        and actor_ctx.account_id is not None
        and actor_ctx.employee_id is not None
    ):
        actor_type = TenantAuditActorType.ACCOUNT
        actor_account_id: UUID | None = actor_ctx.account_id
        actor_employee_id: UUID | None = actor_ctx.employee_id
    else:
        actor_type = TenantAuditActorType.SYSTEM
        actor_account_id = None
        actor_employee_id = None

    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_SCHEDULE_RUN,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        outcome=outcome,
        denied_reason=(denied_reason[:128] if denied_reason else None)
        if outcome is TenantAuditOutcome.DENIED
        else None,
        target_type="analysis_schedule_run",
        target_id=run_id,
        detail={
            "schedule_id": str(schedule_id),
            "run_id": str(run_id),
            "idempotency_key": idempotency_key,
            "status": status,
            "reason": reason,
        },
    )


async def _acquire_or_replay_run_row(
    db: AsyncSession,
    *,
    schedule: AnalysisSchedule,
    idempotency_key: str,
    trigger_source: dto.TriggerSource,
    now: datetime,
    target_initial_status: AnalysisScheduleRunStatus,
    existing_run_id: UUID | None = None,
    stale_running_timeout_seconds: int = _STALE_RUNNING_TIMEOUT_SECONDS,
) -> tuple[AnalysisScheduleRun, bool]:
    """在写事务内原子获取或幂等复用调度运行台账行；返回 (run_row, is_deduplicated_replay)。"""
    if existing_run_id is not None:
        existing = await db.scalar(
            sa.select(AnalysisScheduleRun)
            .where(AnalysisScheduleRun.id == existing_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if existing is None or existing.schedule_id != schedule.id:
            raise AppError(ErrorCode.NOT_FOUND, "调度运行台账不存在")
        if existing.delivered_at is not None or existing.status in _TERMINAL_OR_HOLDING_STATUSES:
            return existing, True
        if existing.status == AnalysisScheduleRunStatus.RUNNING.value:
            if not _is_stale_running_run(
                existing,
                now=now,
                stale_running_timeout_seconds=stale_running_timeout_seconds,
            ):
                return existing, True
            existing.attempt_count += 1
            existing.error_code = None
            existing.error_message = None
            existing.finished_at = None
        elif existing.status == AnalysisScheduleRunStatus.FAILED.value:
            existing.attempt_count += 1
            existing.error_code = None
            existing.error_message = None
            existing.finished_at = None
        existing.status = target_initial_status.value
        if target_initial_status is AnalysisScheduleRunStatus.RUNNING:
            existing.started_at = now
            existing.result_summary_json = {
                **(existing.result_summary_json or {}),
                "heartbeat_at": now.isoformat(),
            }
        await db.flush()
        return existing, False

    new_run_id = uuid4()
    initial_summary: dict[str, Any] = (
        {"heartbeat_at": now.isoformat()} if target_initial_status is AnalysisScheduleRunStatus.RUNNING else {}
    )
    insert_stmt = (
        pg_insert(AnalysisScheduleRun)
        .values(
            id=new_run_id,
            schedule_id=schedule.id,
            idempotency_key=idempotency_key,
            trigger_source=trigger_source,
            status=target_initial_status.value,
            attempt_count=1,
            result_summary_json=initial_summary,
            started_at=now if target_initial_status is AnalysisScheduleRunStatus.RUNNING else None,
            created_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_analysis_schedule_runs_idempotency")
        .returning(AnalysisScheduleRun.id)
    )
    inserted_id = await db.scalar(insert_stmt)
    if inserted_id is not None:
        created = await db.get(AnalysisScheduleRun, inserted_id, with_for_update=True)
        assert created is not None
        return created, False

    existing = await db.scalar(
        sa.select(AnalysisScheduleRun)
        .where(AnalysisScheduleRun.idempotency_key == idempotency_key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if existing is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "未能获取幂等调度运行台账，请重试")
    if existing.schedule_id != schedule.id:
        raise AppError(
            ErrorCode.OBJECT_IN_USE, "该幂等键已被其他分析调度运行占用", detail={"reason": "idempotency_key_conflict"}
        )

    # 已交付、已终态或待人工复核：严格幂等返回，绝不重复执行或二次交付
    if existing.delivered_at is not None or existing.status in _TERMINAL_OR_HOLDING_STATUSES:
        return existing, True

    # 正在执行中：若未超时则幂等去重返回；若超过崩溃接管阈值且未交付则递增 attempt_count 安全接管恢复
    if existing.status == AnalysisScheduleRunStatus.RUNNING.value:
        if not _is_stale_running_run(existing, now=now, stale_running_timeout_seconds=stale_running_timeout_seconds):
            return existing, True
        existing.attempt_count += 1
        existing.error_code = None
        existing.error_message = None
        existing.finished_at = None
    elif (
        existing.status == AnalysisScheduleRunStatus.QUEUED.value
        and target_initial_status is AnalysisScheduleRunStatus.QUEUED
    ):
        return existing, True
    # 前次瞬时故障失败且未交付（delivered_at IS NULL）：复用同一台账记录重试并递增 attempt_count
    elif existing.status == AnalysisScheduleRunStatus.FAILED.value:
        existing.attempt_count += 1
        existing.error_code = None
        existing.error_message = None
        existing.finished_at = None

    existing.status = target_initial_status.value
    if target_initial_status is AnalysisScheduleRunStatus.RUNNING:
        existing.started_at = now
        existing.result_summary_json = {
            **(existing.result_summary_json or {}),
            "heartbeat_at": now.isoformat(),
        }
    await db.flush()
    return existing, False


async def _persist_blocked_revoked(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule: AnalysisSchedule,
    run_row: AnalysisScheduleRun,
    actor_ctx: TenantContext | None,
    reason: str,
    message: str,
    now: datetime,
) -> dto.ScheduleRunItem:
    """持久化撤权阻断状态：运行台账标为 blocked_revoked、调度标为 revoked、写 DENIED 审计且零交付。"""
    clean_msg = _sanitize_text(message) or "调度负责人权限已撤销，本次执行已阻断"
    run_row.status = AnalysisScheduleRunStatus.BLOCKED_REVOKED.value
    run_row.delivered_at = None
    run_row.error_code = "permission_revoked"
    run_row.error_message = clean_msg
    run_row.finished_at = now
    run_row.result_summary_json = {
        **(run_row.result_summary_json or {}),
        "blocked_reason": reason,
        "delivery_count": 0,
    }

    schedule.status = AnalysisScheduleStatus.REVOKED.value
    schedule.next_run_at = None
    schedule.last_run_at = now
    schedule.last_run_status = AnalysisScheduleRunStatus.BLOCKED_REVOKED.value
    schedule.updated_at = now
    await db.flush()

    await _write_schedule_run_audit(
        db,
        actor_ctx=actor_ctx,
        schedule_id=schedule.id,
        run_id=run_row.id,
        idempotency_key=run_row.idempotency_key,
        status=AnalysisScheduleRunStatus.BLOCKED_REVOKED.value,
        outcome=TenantAuditOutcome.DENIED,
        reason=reason,
        denied_reason=clean_msg,
    )
    await db.refresh(run_row)
    item = _to_run_item(run_row, deduplicated=False)
    await db.commit()
    await platform.rollback()
    return item


async def _lock_schedule_and_run_fresh(
    db: AsyncSession,
    *,
    schedule_id: UUID,
    run_id: UUID,
) -> tuple[AnalysisSchedule | None, AnalysisScheduleRun | None]:
    """加行锁并强制从数据库重载调度定义与运行台账，彻底规避会话身份映射缓存陈旧读。"""
    live_schedule = await db.scalar(
        sa.select(AnalysisSchedule)
        .where(AnalysisSchedule.id == schedule_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    live_run = await db.scalar(
        sa.select(AnalysisScheduleRun)
        .where(AnalysisScheduleRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return live_schedule, live_run


def _is_fenced_out_or_finalized(live_run: AnalysisScheduleRun, *, claimed_attempt: int) -> bool:
    """检查运行台账是否已交付/已终态/待复核，或已被更新的执行尝试接管（防重入令牌校验）。"""
    if live_run.delivered_at is not None or live_run.status in _TERMINAL_OR_HOLDING_STATUSES:
        return True
    if live_run.status != AnalysisScheduleRunStatus.RUNNING.value:
        return True
    return int(live_run.attempt_count) != claimed_attempt


async def _invoke_post_commit_delivery_hook(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    run_id: UUID,
    actor_ctx: TenantContext | None,
    committed_item: dto.ScheduleRunItem,
    on_deliver: DeliveryHook | None,
) -> dto.ScheduleRunItem:
    """在数据库业务提交彻底成功后执行外部交付钩子。

    钩子异常时严禁将已提交业务回滚式标为 failed 或清空 delivered_at（防止派生刷新或画布计算被重算重发），
    仅记录结构化告警、写入 delivery_hook_failed 标记与独立审计。
    """
    if on_deliver is None:
        return committed_item

    sched_snap = await db.scalar(
        sa.select(AnalysisSchedule).where(AnalysisSchedule.id == schedule_id).execution_options(populate_existing=True)
    )
    run_snap = await db.scalar(
        sa.select(AnalysisScheduleRun).where(AnalysisScheduleRun.id == run_id).execution_options(populate_existing=True)
    )
    # 结束只读查询事务（rollback）前必须先将已完整加载的快照脱离 session，
    # 否则 rollback 会过期全部绑定属性，导致回调读取 sched/run 字段时触发隐式 I/O 与 MissingGreenlet。
    if sched_snap is not None:
        db.expunge(sched_snap)
    if run_snap is not None:
        db.expunge(run_snap)
    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()
    if sched_snap is None or run_snap is None:
        return committed_item

    try:
        await on_deliver(sched_snap, run_snap)
    except Exception as deliver_exc:
        err_type = type(deliver_exc).__name__
        logger.warning(
            "分析调度业务已提交但提交后交付钩子执行失败，已保留成功终态避免重算重发",
            extra={
                "schedule_id": str(schedule_id),
                "run_id": str(run_id),
                "error_type": err_type,
            },
        )
        try:
            if db.in_transaction():
                await db.rollback()
            live_schedule, live_run = await _lock_schedule_and_run_fresh(db, schedule_id=schedule_id, run_id=run_id)
            if live_schedule is not None and live_run is not None:
                live_run.result_summary_json = {
                    **(live_run.result_summary_json or {}),
                    "delivery_hook_failed": True,
                    "delivery_error_type": err_type,
                }
                await db.flush()
                await _write_schedule_run_audit(
                    db,
                    actor_ctx=actor_ctx,
                    schedule_id=live_schedule.id,
                    run_id=live_run.id,
                    idempotency_key=live_run.idempotency_key,
                    status=live_run.status,
                    outcome=TenantAuditOutcome.DENIED,
                    reason="post_commit_delivery_hook_failed",
                    denied_reason=f"业务已提交但交付钩子异常（错误类型：{err_type}）",
                )
                await db.refresh(live_run)
                updated_item = _to_run_item(live_run, deduplicated=False)
                await db.commit()
                await platform.rollback()
                return updated_item
            if db.in_transaction():
                await db.rollback()
        except Exception as mark_exc:
            logger.warning(
                "记录提交后交付钩子失败状态时发生异常",
                extra={"schedule_id": str(schedule_id), "run_id": str(run_id), "error_type": type(mark_exc).__name__},
            )
            with contextlib.suppress(Exception):
                if db.in_transaction():
                    await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        return committed_item

    return committed_item


async def execute_schedule_run(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    schedule_id: UUID,
    trigger_source: dto.TriggerSource = "manual",
    idempotency_key: str | None = None,
    enqueue_only: bool = False,
    parameter_overrides: Mapping[str, Scalar] | None = None,
    existing_run_id: UUID | None = None,
    actor_ctx: TenantContext | None = None,
    box: SecretBox | None = None,
    settings: Settings | None = None,
    clock: UtcClock = utc_now,
    on_deliver: DeliveryHook | None = None,
    stale_running_timeout_seconds: int = _STALE_RUNNING_TIMEOUT_SECONDS,
) -> dto.ScheduleRunItem:
    """执行或入队一次分析调度运行（含实时撤权阻断、临时 Excel 复核、幂等交付台账与自动报告人工门禁）。"""
    now = read_clock(clock)
    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()

    # 1. 加锁加载调度定义、检查已存在幂等命中、临时 Excel 红线与实时负责人撤权
    schedule = await db.scalar(
        sa.select(AnalysisSchedule)
        .where(AnalysisSchedule.id == schedule_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if schedule is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")

    resolved_key = build_idempotency_key(
        schedule.id,
        trigger_source,
        now=now,
        explicit_key=idempotency_key,
    )

    # 先检查是否存在已交付/已终态/待复核的幂等重放记录：命中即直接返回，不产生二次执行或二次交付
    if existing_run_id is not None:
        pre_existing = await db.scalar(
            sa.select(AnalysisScheduleRun)
            .where(AnalysisScheduleRun.id == existing_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    else:
        pre_existing = await db.scalar(
            sa.select(AnalysisScheduleRun)
            .where(AnalysisScheduleRun.idempotency_key == resolved_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    if pre_existing is not None:
        if pre_existing.schedule_id != schedule.id:
            await db.rollback()
            await platform.rollback()
            raise AppError(
                ErrorCode.OBJECT_IN_USE,
                "该幂等键已被其他分析调度运行占用",
                detail={"reason": "idempotency_key_conflict"},
            )
        if pre_existing.delivered_at is not None or pre_existing.status in _TERMINAL_OR_HOLDING_STATUSES:
            item = _to_run_item(pre_existing, deduplicated=True)
            await db.rollback()
            await platform.rollback()
            return item
        if pre_existing.status == AnalysisScheduleRunStatus.RUNNING.value and not _is_stale_running_run(
            pre_existing,
            now=now,
            stale_running_timeout_seconds=stale_running_timeout_seconds,
        ):
            item = _to_run_item(pre_existing, deduplicated=True)
            await db.rollback()
            await platform.rollback()
            return item
        if enqueue_only and pre_existing.status == AnalysisScheduleRunStatus.QUEUED.value:
            item = _to_run_item(pre_existing, deduplicated=True)
            await db.rollback()
            await platform.rollback()
            return item

    if schedule.status == AnalysisScheduleStatus.PAUSED.value:
        await db.rollback()
        await platform.rollback()
        raise AppError(ErrorCode.VALIDATION_FAILED, "分析调度已暂停，请先恢复后再触发运行")

    # 执行前再次核验目标资产不含未持久化临时 ExcelNode（防创建后篡改画布）
    try:
        await _assert_no_temp_excel_for_target(
            db,
            target_kind=AnalysisScheduleTargetKind(schedule.target_kind),
            canvas_id=schedule.canvas_id,
            derived_dataset_id=schedule.derived_dataset_id,
            report_id=schedule.report_id,
            report_template_id=schedule.report_template_id,
        )
    except AppError:
        await db.rollback()
        await platform.rollback()
        raise

    # 实时权限复核：若调度已撤权或负责人权限/成员资格/上游来源授权任一被撤销，立即阻断且零交付
    if schedule.status == AnalysisScheduleStatus.REVOKED.value:
        owner_ctx: TenantContext | None = None
        revoke_reason: str | None = "schedule_already_revoked"
        revoke_msg: str | None = "该调度已因权限撤销处于阻断状态，无法执行"
    else:
        owner_ctx, revoke_reason, revoke_msg = await _verify_schedule_owner_live_access(
            db,
            platform,
            tenant_id=tenant_id,
            schedule=schedule,
            now=now,
        )

    if owner_ctx is None:
        run_row, is_dedup = await _acquire_or_replay_run_row(
            db,
            schedule=schedule,
            idempotency_key=resolved_key,
            trigger_source=trigger_source,
            now=now,
            target_initial_status=AnalysisScheduleRunStatus.BLOCKED_REVOKED,
            existing_run_id=existing_run_id,
            stale_running_timeout_seconds=stale_running_timeout_seconds,
        )
        if is_dedup:
            item = _to_run_item(run_row, deduplicated=True)
            await db.rollback()
            await platform.rollback()
            return item
        return await _persist_blocked_revoked(
            db,
            platform,
            schedule=schedule,
            run_row=run_row,
            actor_ctx=actor_ctx,
            reason=revoke_reason or "permission_revoked",
            message=revoke_msg or "调度负责人权限已撤销，本次执行已阻断",
            now=now,
        )

    # 仅入队模式：写入运行台账（queued）并通过发件箱门面投递至租户发件箱
    if enqueue_only:
        run_row, is_dedup = await _acquire_or_replay_run_row(
            db,
            schedule=schedule,
            idempotency_key=resolved_key,
            trigger_source=trigger_source,
            now=now,
            target_initial_status=AnalysisScheduleRunStatus.QUEUED,
            existing_run_id=existing_run_id,
            stale_running_timeout_seconds=stale_running_timeout_seconds,
        )
        if is_dedup:
            item = _to_run_item(run_row, deduplicated=True)
            await db.rollback()
            await platform.rollback()
            return item

        outbox_res = await enqueue_tenant_task(
            db,
            dto.ANALYSIS_SCHEDULE_TASK_NAME,
            dto.AnalysisScheduleTaskPayload(
                payload_version=1,
                tenant_id=tenant_id,
                schedule_id=schedule.id,
                run_id=run_row.id,
                parameter_overrides=dict(parameter_overrides or {}),
            ),
            business_op_id=run_row.id,
            run_no=run_row.attempt_count,
            meta=TaskCenterMeta(
                kind=dto.ANALYSIS_SCHEDULE_TASK_NAME,
                title=f"分析调度：{schedule.name[:60]}",
                initiator_account_id=actor_ctx.account_id if actor_ctx is not None else schedule.owner_account_id,
                initiator_employee_id=actor_ctx.employee_id if actor_ctx is not None else schedule.owner_employee_id,
                subject_type="analysis_schedule_run",
                subject_id=str(run_row.id),
                stage_label="已受理，等待后台执行",
            ),
        )
        run_row.outbox_id = outbox_res.business_op_id
        run_row.result_summary_json = {
            **(run_row.result_summary_json or {}),
            "outbox_seq_id": outbox_res.outbox_id,
            "delivery_count": 0,
        }
        schedule.last_run_at = now
        schedule.last_run_status = AnalysisScheduleRunStatus.QUEUED.value
        schedule.updated_at = now
        await db.flush()

        await _write_schedule_run_audit(
            db,
            actor_ctx=actor_ctx,
            schedule_id=schedule.id,
            run_id=run_row.id,
            idempotency_key=run_row.idempotency_key,
            status=AnalysisScheduleRunStatus.QUEUED.value,
            outcome=TenantAuditOutcome.ALLOWED,
            reason=None,
        )
        await db.refresh(run_row)
        item = _to_run_item(run_row, deduplicated=False)
        await db.commit()
        await platform.rollback()
        return item

    # 同步执行前先校验执行依赖（SecretBox / Settings）就位
    if box is None or settings is None:
        await db.rollback()
        await platform.rollback()
        raise RuntimeError("同步执行调度必须提供 SecretBox 与 Settings")

    # 2. 原子占位或复用运行台账行进入 running 状态并提交，释放锁后再执行耗时计算
    run_row, is_dedup = await _acquire_or_replay_run_row(
        db,
        schedule=schedule,
        idempotency_key=resolved_key,
        trigger_source=trigger_source,
        now=now,
        target_initial_status=AnalysisScheduleRunStatus.RUNNING,
        existing_run_id=existing_run_id,
        stale_running_timeout_seconds=stale_running_timeout_seconds,
    )
    if is_dedup:
        item = _to_run_item(run_row, deduplicated=True)
        await db.rollback()
        await platform.rollback()
        return item

    run_id = run_row.id
    claimed_attempt = int(run_row.attempt_count)
    target_kind = AnalysisScheduleTargetKind(schedule.target_kind)
    target_canvas_id = schedule.canvas_id
    target_derived_id = schedule.derived_dataset_id
    target_report_id = schedule.report_id
    target_report_template_id = schedule.report_template_id
    merged_params: dict[str, Scalar] = {
        **dict(schedule.parameters_json or {}),
        **dict(parameter_overrides or {}),
    }
    delivery_cfg = dict(schedule.delivery_config_json or {})

    await db.commit()
    await platform.rollback()

    # 启动独立短事务心跳续约（仅在可取到 AsyncEngine 且超时阈值 > 0 时启用），防止合法长任务被僵死巡检误杀
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    hb_engine = _extract_async_engine_from_session(db)
    if hb_engine is not None and stale_running_timeout_seconds > 0:
        hb_interval = max(1.0, min(30.0, stale_running_timeout_seconds / 3.0))
        heartbeat_task = asyncio.create_task(
            _heartbeat_schedule_run_loop(
                hb_engine,
                run_id=run_id,
                claimed_attempt=claimed_attempt,
                interval_seconds=hb_interval,
                stop_event=heartbeat_stop,
                clock=clock,
            ),
            name=f"schedule-run-heartbeat-{run_id}",
        )

    async def _stop_heartbeat() -> None:
        if heartbeat_task is None:
            return
        heartbeat_stop.set()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task

    # 3. 按三类目标执行实际计算，并捕获瞬时运行或提交失败进入可重试 failed 态（delivered_at 必为 None）
    try:
        if target_kind is AnalysisScheduleTargetKind.CANVAS_RUN:
            assert target_canvas_id is not None
            outcome = await _run_canvas_target(
                owner_ctx,
                db,
                platform,
                schedule_canvas_id=target_canvas_id,
                parameters=merged_params,
                delivery_config=delivery_cfg,
                box=box,
                settings=settings,
                clock=clock,
            )
        elif target_kind is AnalysisScheduleTargetKind.DERIVED_REFRESH:
            assert target_derived_id is not None
            committed_derived_item: dto.ScheduleRunItem | None = None

            async def _finalize_derived_schedule_in_tx(
                tx_db: AsyncSession,
                refreshed: p2a.DerivedDatasetChange,
            ) -> None:
                nonlocal committed_derived_item
                live_schedule_tx, live_run_tx = await _lock_schedule_and_run_fresh(
                    tx_db, schedule_id=schedule_id, run_id=run_id
                )
                if live_schedule_tx is None or live_run_tx is None:
                    raise AppError(ErrorCode.NOT_FOUND, "调度或运行台账在执行期间已删除")
                if _is_fenced_out_or_finalized(live_run_tx, claimed_attempt=claimed_attempt):
                    raise _ScheduleAlreadyDeliveredInTxError(_to_run_item(live_run_tx, deduplicated=True))

                finished_at_tx = read_clock(clock)
                await _assert_no_temp_excel_for_target(
                    tx_db,
                    target_kind=AnalysisScheduleTargetKind(live_schedule_tx.target_kind),
                    canvas_id=live_schedule_tx.canvas_id,
                    derived_dataset_id=live_schedule_tx.derived_dataset_id,
                    report_id=live_schedule_tx.report_id,
                    report_template_id=live_schedule_tx.report_template_id,
                )
                rechecked_ctx_tx, re_reason_tx, re_msg_tx = await _verify_schedule_owner_live_access(
                    tx_db,
                    platform,
                    tenant_id=tenant_id,
                    schedule=live_schedule_tx,
                    now=finished_at_tx,
                )
                if rechecked_ctx_tx is None:
                    raise _ScheduleRevokedInTxError(
                        re_reason_tx or "permission_revoked",
                        re_msg_tx or "调度负责人在交付前权限已撤销，本次派生刷新已整体回滚并阻断",
                    )

                live_run_tx.result_summary_json = {
                    "target_kind": AnalysisScheduleTargetKind.DERIVED_REFRESH.value,
                    "dataset_id": str(refreshed.id),
                    "dataset_version": refreshed.version,
                    "snapshot_id": str(refreshed.snapshot_id),
                    "snapshot_version": refreshed.snapshot_version,
                    "source_canvas_id": str(refreshed.source_canvas_id),
                    "source_canvas_version": refreshed.source_canvas_version,
                    "row_count": refreshed.row_count,
                    "source_sha256": refreshed.source_sha256,
                    "delivery_count": 1,
                }
                live_run_tx.status = AnalysisScheduleRunStatus.SUCCEEDED.value
                live_run_tx.delivered_at = finished_at_tx
                live_run_tx.error_code = None
                live_run_tx.error_message = None
                live_run_tx.finished_at = finished_at_tx

                live_schedule_tx.last_run_at = finished_at_tx
                live_schedule_tx.last_run_status = AnalysisScheduleRunStatus.SUCCEEDED.value
                if (
                    live_schedule_tx.trigger_kind == AnalysisScheduleTriggerKind.CRON.value
                    and live_schedule_tx.cron_expr
                ):
                    with contextlib.suppress(ValueError):
                        live_schedule_tx.next_run_at = dto.compute_next_cron_run(
                            live_schedule_tx.cron_expr,
                            timezone=live_schedule_tx.timezone,
                            after=finished_at_tx,
                        )
                live_schedule_tx.updated_at = finished_at_tx
                await tx_db.flush()

                await _write_schedule_run_audit(
                    tx_db,
                    actor_ctx=actor_ctx,
                    schedule_id=live_schedule_tx.id,
                    run_id=live_run_tx.id,
                    idempotency_key=live_run_tx.idempotency_key,
                    status=AnalysisScheduleRunStatus.SUCCEEDED.value,
                    outcome=TenantAuditOutcome.ALLOWED,
                    reason=None,
                )
                await tx_db.refresh(live_run_tx)
                committed_derived_item = _to_run_item(live_run_tx, deduplicated=False)

            await _run_derived_refresh_target(
                owner_ctx,
                db,
                platform,
                derived_dataset_id=target_derived_id,
                run_id=run_id,
                parameters=merged_params,
                box=box,
                settings=settings,
                clock=clock,
                before_commit_in_tx=_finalize_derived_schedule_in_tx,
            )
            assert committed_derived_item is not None
            await platform.rollback()
            await _stop_heartbeat()
            # 交付钩子严格在事务提交成功后触发；即使钩子失败也绝不回滚已提交的派生快照与成功终态
            return await _invoke_post_commit_delivery_hook(
                db,
                platform,
                schedule_id=schedule_id,
                run_id=run_id,
                actor_ctx=actor_ctx,
                committed_item=committed_derived_item,
                on_deliver=on_deliver,
            )
        else:
            outcome = await _run_auto_report_draft_target(
                owner_ctx,
                db,
                platform,
                schedule_id=schedule_id,
                run_id=run_id,
                report_id=target_report_id,
                report_template_id=target_report_template_id,
                parameters=merged_params,
                delivery_config=delivery_cfg,
                box=box,
                settings=settings,
                clock=clock,
            )

        # 4. 写前防 TOCTOU 二次复核与单一落账交付
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()

        live_schedule, live_run = await _lock_schedule_and_run_fresh(db, schedule_id=schedule_id, run_id=run_id)
        if live_schedule is None or live_run is None:
            raise AppError(ErrorCode.NOT_FOUND, "调度或运行台账在执行期间已删除")
        if _is_fenced_out_or_finalized(live_run, claimed_attempt=claimed_attempt):
            item = _to_run_item(
                live_run,
                deduplicated=not _is_same_attempt_finalized(live_run, claimed_attempt=claimed_attempt),
            )
            await db.rollback()
            await platform.rollback()
            return item

        finished_at = read_clock(clock)
        await _assert_no_temp_excel_for_target(
            db,
            target_kind=AnalysisScheduleTargetKind(live_schedule.target_kind),
            canvas_id=live_schedule.canvas_id,
            derived_dataset_id=live_schedule.derived_dataset_id,
            report_id=live_schedule.report_id,
            report_template_id=live_schedule.report_template_id,
        )
        rechecked_ctx, re_reason, re_msg = await _verify_schedule_owner_live_access(
            db,
            platform,
            tenant_id=tenant_id,
            schedule=live_schedule,
            now=finished_at,
        )
        if rechecked_ctx is None:
            return await _persist_blocked_revoked(
                db,
                platform,
                schedule=live_schedule,
                run_row=live_run,
                actor_ctx=actor_ctx,
                reason=re_reason or "permission_revoked",
                message=re_msg or "调度负责人在交付前权限已撤销，本次交付已阻断",
                now=finished_at,
            )

        if outcome.requires_human_review:
            # Q46 人工复核门禁：仅写入脱敏待复核草稿，delivered_at 必保持 None，严禁自动对外发布
            live_run.draft_report_snapshot_json = outcome.draft_report_snapshot
            live_run.result_summary_json = outcome.result_summary
            live_run.status = AnalysisScheduleRunStatus.PENDING_REVIEW.value
            live_run.delivered_at = None
            live_run.error_code = None
            live_run.error_message = None
            live_run.finished_at = finished_at
            final_status = AnalysisScheduleRunStatus.PENDING_REVIEW.value
        else:
            live_run.result_summary_json = outcome.result_summary
            live_run.status = AnalysisScheduleRunStatus.SUCCEEDED.value
            live_run.delivered_at = finished_at
            live_run.error_code = None
            live_run.error_message = None
            live_run.finished_at = finished_at
            final_status = AnalysisScheduleRunStatus.SUCCEEDED.value

        live_schedule.last_run_at = finished_at
        live_schedule.last_run_status = final_status
        if live_schedule.trigger_kind == AnalysisScheduleTriggerKind.CRON.value and live_schedule.cron_expr:
            with contextlib.suppress(ValueError):
                live_schedule.next_run_at = dto.compute_next_cron_run(
                    live_schedule.cron_expr,
                    timezone=live_schedule.timezone,
                    after=finished_at,
                )
        live_schedule.updated_at = finished_at
        await db.flush()

        await _write_schedule_run_audit(
            db,
            actor_ctx=actor_ctx,
            schedule_id=live_schedule.id,
            run_id=live_run.id,
            idempotency_key=live_run.idempotency_key,
            status=final_status,
            outcome=TenantAuditOutcome.ALLOWED,
            reason=None,
        )
        await db.refresh(live_run)
        item = _to_run_item(live_run, deduplicated=False)
        await db.commit()
        await platform.rollback()
        await _stop_heartbeat()
        if not outcome.requires_human_review:
            return await _invoke_post_commit_delivery_hook(
                db,
                platform,
                schedule_id=schedule_id,
                run_id=run_id,
                actor_ctx=actor_ctx,
                committed_item=item,
                on_deliver=on_deliver,
            )
        return item
    except _ScheduleAlreadyDeliveredInTxError as already_exc:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        return already_exc.item
    except _ScheduleRevokedInTxError as rev_exc:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        revoked_at = read_clock(clock)
        live_schedule, live_run = await _lock_schedule_and_run_fresh(db, schedule_id=schedule_id, run_id=run_id)
        if live_schedule is not None and live_run is not None:
            if _is_fenced_out_or_finalized(live_run, claimed_attempt=claimed_attempt):
                item = _to_run_item(
                    live_run,
                    deduplicated=not _is_same_attempt_finalized(live_run, claimed_attempt=claimed_attempt),
                )
                await db.rollback()
                await platform.rollback()
                return item
            return await _persist_blocked_revoked(
                db,
                platform,
                schedule=live_schedule,
                run_row=live_run,
                actor_ctx=actor_ctx,
                reason=rev_exc.reason,
                message=rev_exc.message,
                now=revoked_at,
            )
        raise AppError(ErrorCode.PERMISSION_DENIED, rev_exc.message, detail={"reason": rev_exc.reason}) from None
    except AppError as exc:
        if exc.code is ErrorCode.VALIDATION_FAILED and (exc.detail or {}).get("reason") == (
            "schedule_temp_excel_forbidden"
        ):
            if db.in_transaction():
                await db.rollback()
            if platform.in_transaction():
                await platform.rollback()
            raise

        # 瞬时或业务执行错误：写回 failed 前强制加锁重读并校验防重入令牌，
        # 严禁覆写已成功提交的终态台账（含提交后异常场景）或已被新尝试接管的运行记录。
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        failed_at = read_clock(clock)
        live_schedule, live_run = await _lock_schedule_and_run_fresh(db, schedule_id=schedule_id, run_id=run_id)
        if live_schedule is not None and live_run is not None:
            if _is_fenced_out_or_finalized(live_run, claimed_attempt=claimed_attempt):
                item = _to_run_item(
                    live_run,
                    deduplicated=not _is_same_attempt_finalized(live_run, claimed_attempt=claimed_attempt),
                )
                await db.rollback()
                await platform.rollback()
                return item
            clean_err = _sanitize_text(exc.message) or "调度执行失败"
            live_run.status = AnalysisScheduleRunStatus.FAILED.value
            live_run.delivered_at = None
            live_run.error_code = exc.code.value[:64]
            live_run.error_message = clean_err
            live_run.finished_at = failed_at
            live_run.result_summary_json = {
                **(live_run.result_summary_json or {}),
                "delivery_count": 0,
            }
            live_schedule.last_run_at = failed_at
            live_schedule.last_run_status = AnalysisScheduleRunStatus.FAILED.value
            live_schedule.updated_at = failed_at
            await db.flush()
            await _write_schedule_run_audit(
                db,
                actor_ctx=actor_ctx,
                schedule_id=live_schedule.id,
                run_id=live_run.id,
                idempotency_key=live_run.idempotency_key,
                status=AnalysisScheduleRunStatus.FAILED.value,
                outcome=TenantAuditOutcome.DENIED,
                reason=exc.code.value,
                denied_reason=clean_err,
            )
            await db.refresh(live_run)
            item = _to_run_item(live_run, deduplicated=False)
            await db.commit()
            await platform.rollback()
            return item
        raise
    except Exception as exc:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        failed_at = read_clock(clock)
        live_schedule, live_run = await _lock_schedule_and_run_fresh(db, schedule_id=schedule_id, run_id=run_id)
        if live_schedule is not None and live_run is not None:
            if _is_fenced_out_or_finalized(live_run, claimed_attempt=claimed_attempt):
                item = _to_run_item(
                    live_run,
                    deduplicated=not _is_same_attempt_finalized(live_run, claimed_attempt=claimed_attempt),
                )
                await db.rollback()
                await platform.rollback()
                return item
            err_type = type(exc).__name__
            logger.exception(
                "分析调度执行发生未预期异常",
                extra={"schedule_id": str(schedule_id), "run_id": str(run_id), "error_type": err_type},
            )
            clean_err = f"调度执行异常（错误类型：{err_type}），请稍后重试或联系管理员"
            live_run.status = AnalysisScheduleRunStatus.FAILED.value
            live_run.delivered_at = None
            live_run.error_code = "execution_failed"
            live_run.error_message = clean_err
            live_run.finished_at = failed_at
            live_run.result_summary_json = {
                **(live_run.result_summary_json or {}),
                "delivery_count": 0,
            }
            live_schedule.last_run_at = failed_at
            live_schedule.last_run_status = AnalysisScheduleRunStatus.FAILED.value
            live_schedule.updated_at = failed_at
            await db.flush()
            await _write_schedule_run_audit(
                db,
                actor_ctx=actor_ctx,
                schedule_id=live_schedule.id,
                run_id=live_run.id,
                idempotency_key=live_run.idempotency_key,
                status=AnalysisScheduleRunStatus.FAILED.value,
                outcome=TenantAuditOutcome.DENIED,
                reason="execution_failed",
                denied_reason=clean_err,
            )
            await db.refresh(live_run)
            item = _to_run_item(live_run, deduplicated=False)
            await db.commit()
            await platform.rollback()
            return item
        raise
    finally:
        await _stop_heartbeat()


async def trigger_schedule_run(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    payload: dto.TriggerScheduleRequest | None = None,
    box: SecretBox | None = None,
    settings: Settings | None = None,
    clock: UtcClock = utc_now,
    on_deliver: DeliveryHook | None = None,
) -> dto.ScheduleRunItem:
    """人工或接口触发指定调度运行（校验调用者可见性、实时撤权阻断、幂等交付台账或发件箱入队）。"""
    req = payload or dto.TriggerScheduleRequest()
    _require_schedule_employee(ctx)
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    _require_schedule_employee(ctx)

    schedule = await db.get(AnalysisSchedule, schedule_id)
    if schedule is None:
        await db.rollback()
        await platform.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")

    is_owner = schedule.owner_employee_id == ctx.employee_id
    can_read, can_edit = await _evaluate_schedule_access(ctx, db, schedule)
    if not can_read and not is_owner:
        await db.rollback()
        await platform.rollback()
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")

    # 非调度负责人禁止携带 parameter_overrides（防止代理借用负责人身份按任意参数取数），且必须具备管理/编辑权限
    if not is_owner:
        if req.parameter_overrides:
            await db.rollback()
            await platform.rollback()
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "仅调度负责人可在手动触发时覆盖运行参数",
                detail={"reason": "schedule_override_owner_only"},
            )
        if not can_edit or not has_permission(ctx, ANALYSIS_CANVAS_EXECUTE):
            await db.rollback()
            await platform.rollback()
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅调度负责人或具备管理与执行权限的项目协作者可触发调度")
        if schedule.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=schedule.project_id)
            if not proj.can_read:
                await db.rollback()
                await platform.rollback()
                raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
            if proj.archived or not proj.can_edit_assets or not proj.can_run:
                await db.rollback()
                await platform.rollback()
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许触发该调度")

    await db.rollback()
    await platform.rollback()

    return await execute_schedule_run(
        db,
        platform,
        tenant_id=ctx.tenant_id,
        schedule_id=schedule_id,
        trigger_source=req.trigger_source,
        idempotency_key=req.idempotency_key,
        enqueue_only=req.enqueue_only,
        parameter_overrides=req.parameter_overrides,
        actor_ctx=ctx,
        box=box,
        settings=settings,
        clock=clock,
        on_deliver=on_deliver,
    )


# ---------------------------------------------------------------------------
# 五、自动定期报告人工复核门禁（Q46：approve 发布不可变快照 / reject 驳回不发布）
# ---------------------------------------------------------------------------


async def _verify_reviewer_live_sources_for_publish(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    raw_blocks: list[dict[str, Any]],
    draft: Mapping[str, Any],
) -> None:
    """写前防并发换源撤权复核：核验审核人对草稿全部来源与报告/模板当前画布来源具备实时 run ∩ export。"""
    # 1. 复核报告/模板当前引用的所有画布均不含临时 Excel 且审核人对当前全部来源具备 run ∩ export + code/combine
    blocks = [p2d.ReportBlock.model_validate(item) for item in raw_blocks]
    for block in blocks:
        if block.block_type in {"text", "image"} or (block.block_type == "ai_conclusion" and block.canvas_id is None):
            continue
        if block.canvas_id is None or block.node_id is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "报告当前数据块定义不完整，无法批准发布")
        canvas = await db.get(AnalysisCanvas, block.canvas_id)
        c_access = await canvas_access(ctx, db, canvas) if canvas is not None else None
        if canvas is None or c_access is None or not c_access.can_run or not c_access.can_export:
            raise AppError(ErrorCode.PERMISSION_DENIED, "审核人无权运行或导出报告关联画布，禁止批准发布")
        if _canvas_contains_temp_excel(canvas):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "报告关联画布包含未持久化临时表格，禁止批准发布为正式静态报告",
                detail={"reason": "schedule_temp_excel_forbidden", "canvas_id": str(canvas.id)},
            )
        plan = stored_plan(canvas)
        _sub_plan, sub_graph = export_service._extract_target_subplan(plan, block.node_id)
        export_service._check_python_confirmed(canvas, _sub_plan)
        extra_ops_by_source = export_service._required_extra_operations_by_source(sub_graph)
        for ds_id in sorted({n.config.dataset_id for n in sub_graph.order if isinstance(n, DatasetNode)}):
            ds = await db.get(AnalysisDataset, ds_id)
            if ds is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "报告当前依赖来源数据集已失效，禁止批准发布")
            evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
                ctx,
                db,
                ds,
                project_id=canvas.project_id,
                require_export_operation=True,
            )
            if evaluated is None:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "审核人缺少报告当前来源数据集的导出权限（run ∩ export），禁止批准发布",
                    detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
                )
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=canvas.project_id,
                extra_operations=extra_ops_by_source.get(ds_id, ()),
                baseline_scope_detail=evaluated.row_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "审核人缺少报告当前来源所需的组合或代码权限，禁止批准发布",
                    detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_denied"},
                )

    # 2. 逐项复核草稿冻结证据中的全部来源（防草稿消费来源在复核前被撤权、字段降权或行范围收窄）
    ev = draft.get("evidence")
    if not isinstance(ev, Mapping):
        raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿缺少完整来源证据，禁止批准发布")
    draft_sources = ev.get("sources")
    if not isinstance(draft_sources, list):
        raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿缺少来源清单，禁止批准发布")

    frozen_blocks = draft.get("frozen_blocks") or []
    has_canvas_blocks = any(isinstance(b, Mapping) and b.get("canvas_id") is not None for b in frozen_blocks)
    if has_canvas_blocks and not draft_sources:
        raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿包含画布数据块但缺少来源证据，禁止批准发布")

    for src in draft_sources:
        if not isinstance(src, Mapping) or not src.get("dataset_id"):
            raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿来源证据损坏，禁止批准发布")
        try:
            ds_id = UUID(str(src["dataset_id"]))
            src_project_id = UUID(str(src["canvas_project_id"])) if src.get("canvas_project_id") else None
        except ValueError:
            raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿来源标识无效，禁止批准发布") from None

        if src_project_id is not None:
            s_proj = await evaluate_project_access(db, ctx=ctx, project_id=src_project_id)
            if not s_proj.can_read or s_proj.archived:
                raise AppError(ErrorCode.PERMISSION_DENIED, "审核人无权访问草稿来源所属项目或项目已归档，禁止批准发布")

        ds = await db.get(AnalysisDataset, ds_id)
        if ds is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "待复核草稿依赖的来源数据集已失效，禁止批准发布",
                detail={"dataset_id": str(ds_id), "reason": "source_unavailable"},
            )
        pinned_derived_ver = scope_verify.parse_positive_int(src.get("input_version"))
        is_derived = src.get("kind") == "derived"
        if is_derived and pinned_derived_ver is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "待复核草稿缺少派生来源快照版本依据，禁止批准发布")

        evaluated, denied_reason = await scope_verify.evaluate_source_for_export(
            ctx,
            db,
            ds,
            project_id=src_project_id,
            require_export_operation=True,
            derived_snapshot_version=pinned_derived_ver,
            require_pinned_derived_snapshot=is_derived,
        )
        if evaluated is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "审核人缺少草稿来源数据集的实时导出权限（run ∩ export），禁止批准发布",
                detail={"dataset_id": str(ds_id), "reason": denied_reason or "export_denied"},
            )

        snap_field_levels = src.get("field_levels") or {}
        if isinstance(snap_field_levels, Mapping):
            for col, raw_lvl in snap_field_levels.items():
                base_lvl = FieldPolicyLevel(str(raw_lvl))
                if base_lvl is FieldPolicyLevel.HIDE:
                    continue
                cur_lvl = evaluated.field_levels.get(str(col), FieldPolicyLevel.HIDE)
                if not is_field_level_at_least(cur_lvl, base_lvl):
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "草稿来源字段权限已降级，禁止批准发布",
                        detail={"dataset_id": str(ds_id), "reason": "field_policy_degraded"},
                    )

        snap_scope_detail = src.get("row_scope_detail")
        if not isinstance(snap_scope_detail, Mapping) or not scope_verify.is_row_scope_at_least(
            evaluated.row_scope_detail, snap_scope_detail
        ):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "审核人数据访问范围已收窄，无法覆盖草稿范围，禁止批准发布",
                detail={"dataset_id": str(ds_id), "reason": "row_scope_narrowed"},
            )

        raw_req_ops = src.get("required_operations") or []
        extra_ops = tuple(sorted(str(op) for op in raw_req_ops if str(op) in {"code", "combine"}))
        if extra_ops:
            op_ok, op_reason = await scope_verify.verify_extra_operations_cover_scope(
                ctx,
                db,
                ds,
                definition=evaluated.definition,
                project_id=src_project_id,
                extra_operations=extra_ops,
                baseline_scope_detail=snap_scope_detail,
                uses_legacy_object_grants=evaluated.policy_access.uses_legacy_object_grants,
            )
            if not op_ok:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "草稿来源所需的组合或代码授权已撤销或收窄，禁止批准发布",
                    detail={"dataset_id": str(ds_id), "reason": op_reason or "operation_revoked"},
                )

    org_scopes = ev.get("org_match_scopes") or []
    if isinstance(org_scopes, list):
        for org_scope in org_scopes:
            if isinstance(org_scope, Mapping) and org_scope.get("has_org_match"):
                covers_org, _ = await scope_verify.org_match_scope_status(ctx, db, {"org_match_scope": org_scope})
                if not covers_org:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "审核人组织匹配可见范围已收窄，禁止批准发布",
                        detail={"reason": "org_match_scope_narrowed"},
                    )


async def review_auto_report_run(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    schedule_id: UUID,
    run_id: UUID,
    payload: dto.ReviewScheduleRunRequest,
    storage_root: Path | None = None,
    clock: UtcClock = utc_now,
) -> dto.ScheduleRunItem:
    """自动定期报告人工复核门禁（Q46）：仅人类账号可审批 pending_review 运行记录（兼容报告与可复用模板）。"""
    _require_schedule_employee(ctx)
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    reviewer_account_id, reviewer_employee_id = _require_schedule_employee(ctx)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_DATASET_READ)
    await reports_service._verify_employee_account_binding(
        db,
        account_id=reviewer_account_id,
        employee_id=reviewer_employee_id,
    )

    schedule = await db.get(AnalysisSchedule, schedule_id, with_for_update=True)
    if schedule is None:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    can_read_sched, can_edit_sched = await _evaluate_schedule_access(ctx, db, schedule)
    if not can_read_sched:
        raise AppError(ErrorCode.NOT_FOUND, "分析调度不存在")
    if not can_edit_sched:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色或项目归档状态不允许复核该调度")

    run_row = await db.get(AnalysisScheduleRun, run_id, with_for_update=True)
    if run_row is None or run_row.schedule_id != schedule.id:
        raise AppError(ErrorCode.NOT_FOUND, "调度运行记录不存在")

    if schedule.target_kind != AnalysisScheduleTargetKind.AUTO_REPORT.value or (
        schedule.report_id is None and schedule.report_template_id is None
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "仅自动定期报告调度（auto_report）支持人工复核门禁")
    if run_row.status != AnalysisScheduleRunStatus.PENDING_REVIEW.value:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "仅待人工复核状态（pending_review）的运行记录可执行复核操作",
            detail={"current_status": run_row.status},
        )

    live_report: AnalysisReport | None = None
    live_template: AnalysisReportTemplate | None = None
    if schedule.report_id is not None:
        live_report = await db.get(AnalysisReport, schedule.report_id, with_for_update=True)
        if live_report is None:
            raise AppError(ErrorCode.NOT_FOUND, "关联分析报告不存在")
        rep_caps = await reports_service.evaluate_report_capabilities(ctx, db, live_report)
        if not rep_caps.can_view:
            raise AppError(ErrorCode.NOT_FOUND, "关联分析报告不存在")
        if not rep_caps.can_edit or not rep_caps.can_run or not rep_caps.can_export:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前角色、分享权限或项目归档状态不允许复核并发布该分析报告")
    else:
        assert schedule.report_template_id is not None
        live_template = await db.get(AnalysisReportTemplate, schedule.report_template_id, with_for_update=True)
        if live_template is None:
            raise AppError(ErrorCode.NOT_FOUND, "关联分析报告模板不存在")
        can_read_tpl, _ = await report_templates_service.evaluate_template_access(ctx, db, live_template)
        if not can_read_tpl:
            raise AppError(ErrorCode.NOT_FOUND, "关联分析报告模板不存在")
        if live_template.project_id is not None:
            tpl_proj = await evaluate_project_access(db, ctx=ctx, project_id=live_template.project_id)
            if not tpl_proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "关联分析报告模板不存在")
            if tpl_proj.archived or not tpl_proj.can_edit_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许复核并发布该模板报告")

    reviewed_at = read_clock(clock)
    sanitized_note = _sanitize_text(payload.review_note, max_len=255)

    if payload.action == "reject":
        reject_msg = _sanitize_text(
            sanitized_note or "人工复核已驳回，本次自动报告未对外发布",
            max_len=_MAX_ERROR_MESSAGE_LEN,
        )
        run_row.reviewed_by_employee_id = reviewer_employee_id
        run_row.reviewed_at = reviewed_at
        run_row.status = AnalysisScheduleRunStatus.FAILED.value
        run_row.error_code = "review_rejected"
        run_row.error_message = reject_msg
        run_row.published_snapshot_version = None
        run_row.delivered_at = None
        run_row.finished_at = reviewed_at
        run_row.result_summary_json = {
            **(run_row.result_summary_json or {}),
            "pending_review": False,
            "review_decision": "reject",
            "delivery_count": 0,
        }
        schedule.last_run_status = AnalysisScheduleRunStatus.FAILED.value
        schedule.updated_at = reviewed_at
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_SCHEDULE_REVIEW,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=reviewer_account_id,
            actor_employee_id=reviewer_employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_schedule_run",
            target_id=run_row.id,
            detail={
                "schedule_id": str(schedule.id),
                "run_id": str(run_row.id),
                "decision": "reject",
                "publish_version": None,
                "reason": sanitized_note,
            },
        )
        await db.refresh(run_row)
        item = _to_run_item(run_row, deduplicated=False)
        await db.commit()
        await platform.rollback()
        return item

    # action == "approve": 强校验草稿完整与目标版本一致，再执行写前防并发换源撤权复核（run ∩ export + 无临时 Excel）
    draft = run_row.draft_report_snapshot_json
    if not isinstance(draft, Mapping):
        raise AppError(ErrorCode.VALIDATION_FAILED, "运行记录缺少待复核报告草稿，无法批准发布")

    if live_report is not None:
        draft_report_version = draft.get("report_version")
        if (
            isinstance(draft_report_version, bool)
            or not isinstance(draft_report_version, int)
            or draft_report_version < 1
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "待复核报告草稿缺少有效的基线版本号，禁止批准发布",
                detail={"reason": "draft_report_version_invalid"},
            )
        if draft_report_version != live_report.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "关联分析报告在草稿生成后已发生变更，请重新生成草稿后再复核发布",
                detail={
                    "reason": "report_version_changed",
                    "draft_report_version": draft_report_version,
                    "current_report_version": live_report.version,
                },
            )
        raw_target_blocks = list(live_report.blocks_json or [])
    else:
        assert live_template is not None
        draft_tpl_version = draft.get("template_version")
        if isinstance(draft_tpl_version, bool) or not isinstance(draft_tpl_version, int) or draft_tpl_version < 1:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "待复核模板报告草稿缺少有效的基线版本号，禁止批准发布",
                detail={"reason": "draft_template_version_invalid"},
            )
        if draft_tpl_version != live_template.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "关联报告模板在草稿生成后已发生变更，请重新生成草稿后再复核发布",
                detail={
                    "reason": "template_version_changed",
                    "draft_template_version": draft_tpl_version,
                    "current_template_version": live_template.version,
                },
            )
        raw_target_blocks = list(live_template.blocks_json or [])

    await _verify_reviewer_live_sources_for_publish(ctx, db, raw_blocks=raw_target_blocks, draft=draft)

    raw_frozen_blocks = draft.get("frozen_blocks")
    if not isinstance(raw_frozen_blocks, list):
        raise AppError(ErrorCode.VALIDATION_FAILED, "待复核报告草稿缺少冻结内容块，无法批准发布")
    validated_blocks: list[p2d.RenderedReportBlock] = []
    for item in raw_frozen_blocks:
        parsed_blk = p2d.RenderedReportBlock.model_validate(item)
        if (
            parsed_blk.block_type == "ai_conclusion"
            and parsed_blk.canvas_id is None
            and (
                parsed_blk.conclusion_category in (None, "fact", "statistical_finding")
                or p2d.ai_conclusion_contains_numeric_claim(parsed_blk.title)
                or p2d.ai_conclusion_contains_numeric_claim(parsed_blk.content)
            )
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "待复核草稿包含未绑定画布节点的事实/统计发现或数值断言 AI 结论块，禁止批准封版发布",
                detail={"block_id": parsed_blk.block_id, "reason": "ai_conclusion_missing_evidence_binding"},
            )
        validated_blocks.append(p2d.normalize_rendered_ai_conclusion_for_view(parsed_blk))

    created_paths: list[Path] = []
    created_report_id: UUID | None = None
    try:
        draft_evidence = dict(draft.get("evidence") or {})
        if live_report is not None:
            target_report = live_report
            publish_version = target_report.latest_published_version + 1
            draft_title = str(draft.get("title") or target_report.title).strip() or target_report.title
        else:
            assert live_template is not None
            new_report_id = uuid4()
            created_report_id = new_report_id
            tpl_blocks = [p2d.ReportBlock.model_validate(item) for item in (live_template.blocks_json or [])]
            tpl_image_ids = report_assets.extract_blocks_image_ids(tpl_blocks)
            if tpl_image_ids:
                if storage_root is None:
                    raise RuntimeError("审批含图片的模板自动报告必须提供 storage_root")
                await report_assets.verify_template_owned_images_before_clone(
                    db,
                    tenant_id=ctx.tenant_id,
                    template_id=live_template.id,
                    file_ids=tpl_image_ids,
                    storage_root=storage_root,
                )
                duplicated, created_paths = await files_service.duplicate_files(
                    db,
                    platform,
                    tenant_id=ctx.tenant_id,
                    file_ids=tpl_image_ids,
                    owner_account_id=reviewer_account_id,
                    owner_employee_id=reviewer_employee_id,
                    object_type=report_assets.REPORT_IMAGE_OBJECT_TYPE,
                    object_id=str(new_report_id),
                    category=FileCategory.BUSINESS_ATTACHMENT,
                    storage_root=storage_root,
                    now=reviewed_at,
                )
                id_map = {old: sf.id for old, sf in duplicated.items()}
                str_map = {str(old): str(new) for old, new in id_map.items()}
                tpl_blocks = report_assets.rewrite_blocks_image_ids(tpl_blocks, id_map)
                rewritten_validated: list[p2d.RenderedReportBlock] = []
                for rblk in validated_blocks:
                    if rblk.block_type == "image" and rblk.image_file_id is not None and rblk.image_file_id in id_map:
                        rewritten_validated.append(
                            rblk.model_copy(update={"image_file_id": id_map[rblk.image_file_id]})
                        )
                    elif rblk.block_type == "text" and rblk.content:
                        updated_html = rblk.content
                        for old_s, new_s in str_map.items():
                            updated_html = re.sub(re.escape(old_s), new_s, updated_html, flags=re.IGNORECASE)
                        rewritten_validated.append(rblk.model_copy(update={"content": updated_html}))
                    else:
                        rewritten_validated.append(rblk)
                validated_blocks = rewritten_validated
                raw_ev_images = draft_evidence.get("images")
                if isinstance(raw_ev_images, list):
                    rewritten_ev_images: list[dict[str, Any]] = []
                    for entry in raw_ev_images:
                        if isinstance(entry, Mapping):
                            new_entry = dict(entry)
                            old_fid_s = str(entry.get("file_id") or "")
                            if old_fid_s in str_map:
                                new_entry["file_id"] = str_map[old_fid_s]
                            rewritten_ev_images.append(new_entry)
                    draft_evidence["images"] = rewritten_ev_images

            date_label = reviewed_at.astimezone(UTC).strftime("%Y-%m-%d")
            base_title = str(draft.get("title") or live_template.name).strip() or live_template.name
            draft_title = f"{base_title} ({date_label})"[:120]
            target_report = AnalysisReport(
                id=new_report_id,
                project_id=live_template.project_id,
                title=draft_title,
                description=live_template.description or f"由模板「{live_template.name}」自动调度复核生成"[:255],
                mode=AnalysisReportMode.STATIC.value,
                blocks_json=[b.model_dump(mode="json") for b in tpl_blocks],
                canvas_ids=reports_service._extract_report_canvas_ids(tpl_blocks),
                latest_published_version=0,
                version=1,
                owner_employee_id=reviewer_employee_id,
                created_at=reviewed_at,
                updated_at=reviewed_at,
            )
            db.add(target_report)
            await db.flush()
            await write_tenant_audit(
                db,
                action=TenantAuditAction.ANALYSIS_REPORT_WRITE,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=reviewer_account_id,
                actor_employee_id=reviewer_employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="analysis_report",
                target_id=target_report.id,
                detail={
                    "report_id": str(target_report.id),
                    "version": target_report.version,
                    "mode": target_report.mode,
                    "operation": "create_from_template_schedule",
                    "title": target_report.title,
                },
            )
            publish_version = 1

        frozen_blocks_json = [blk.model_dump(mode="json") for blk in validated_blocks]
        publish_note = sanitized_note or (
            _sanitize_text(str(draft.get("publish_note")), max_len=255)
            if draft.get("publish_note")
            else f"定时调度「{schedule.name}」人工复核发布"[:255]
        )

        evidence_json: dict[str, Any] = {
            **draft_evidence,
            "schema_version": 1,
            "report_id": str(target_report.id),
            "publish_version": publish_version,
            "project_id": str(target_report.project_id) if target_report.project_id else None,
            "schedule_id": str(schedule.id),
            "schedule_run_id": str(run_row.id),
            "reviewed_by_employee_id": str(reviewer_employee_id),
            "published_at": reviewed_at.isoformat(),
        }
        snapshot_sha256 = reports_service._compute_snapshot_sha256(
            report_id=target_report.id,
            publish_version=publish_version,
            title=draft_title,
            publish_note=publish_note,
            frozen_blocks_json=frozen_blocks_json,
            evidence_json=evidence_json,
        )

        snapshot = AnalysisReportSnapshot(
            id=uuid4(),
            report_id=target_report.id,
            publish_version=publish_version,
            publish_note=publish_note,
            title=draft_title,
            frozen_blocks_json=frozen_blocks_json,
            evidence_json=evidence_json,
            snapshot_sha256=snapshot_sha256,
            published_by_account_id=reviewer_account_id,
            published_by_employee_id=reviewer_employee_id,
            published_at=reviewed_at,
        )
        db.add(snapshot)
        target_report.latest_published_version = publish_version
        target_report.updated_at = reviewed_at

        run_row.reviewed_by_employee_id = reviewer_employee_id
        run_row.reviewed_at = reviewed_at
        run_row.published_snapshot_version = publish_version
        run_row.delivered_at = reviewed_at
        run_row.status = AnalysisScheduleRunStatus.PUBLISHED.value
        run_row.finished_at = reviewed_at
        summary_update: dict[str, Any] = {
            **(run_row.result_summary_json or {}),
            "pending_review": False,
            "review_decision": "approve",
            "report_id": str(target_report.id),
            "published_snapshot_id": str(snapshot.id),
            "published_snapshot_version": publish_version,
            "snapshot_sha256": snapshot_sha256,
            "delivery_count": 1,
        }
        if created_report_id is not None:
            summary_update["created_report_id"] = str(created_report_id)
        run_row.result_summary_json = summary_update
        schedule.last_run_status = AnalysisScheduleRunStatus.PUBLISHED.value
        schedule.updated_at = reviewed_at
        await db.flush()

        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_REPORT_PUBLISH,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=reviewer_account_id,
            actor_employee_id=reviewer_employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_report_snapshot",
            target_id=snapshot.id,
            detail={
                "report_id": str(target_report.id),
                "publish_version": publish_version,
                "snapshot_sha256": snapshot_sha256,
                "title": draft_title,
            },
        )
        await write_tenant_audit(
            db,
            action=TenantAuditAction.ANALYSIS_SCHEDULE_REVIEW,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=reviewer_account_id,
            actor_employee_id=reviewer_employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="analysis_schedule_run",
            target_id=run_row.id,
            detail={
                "schedule_id": str(schedule.id),
                "run_id": str(run_row.id),
                "decision": "approve",
                "publish_version": publish_version,
                "reason": sanitized_note,
            },
        )
        await db.refresh(run_row)
        item = _to_run_item(run_row, deduplicated=False)
        await db.commit()
        await platform.rollback()
        return item
    except BaseException:
        if db.in_transaction():
            await db.rollback()
        if platform.in_transaction():
            await platform.rollback()
        report_assets.cleanup_created_paths(created_paths)
        raise


# ---------------------------------------------------------------------------
# 六、数据更新触发辅助与后台队列消费入口
# ---------------------------------------------------------------------------


async def _schedule_depends_on_dataset(
    db: AsyncSession,
    schedule: AnalysisSchedule,
    *,
    dataset_id: UUID,
) -> bool:
    """判定某条调度是否直接或经派生/报告引用了指定上游数据集（委托无环底模 schedule_triggers）。"""
    return await schedule_depends_on_dataset(db, schedule, dataset_id=dataset_id)


async def trigger_on_source_update_schedules(
    db: AsyncSession,
    platform: AsyncSession,
    *,
    tenant_id: UUID,
    dataset_id: UUID,
    source_version: int | str,
    enqueue_only: bool = True,
    box: SecretBox | None = None,
    settings: Settings | None = None,
    clock: UtcClock = utc_now,
) -> list[dto.ScheduleRunItem]:
    """查找依赖指定更新数据源的活跃 on_source_update 调度，以确定性幂等键幂等创建/投递运行记录。"""
    now = read_clock(clock)
    candidates = list(
        (
            await db.scalars(
                sa.select(AnalysisSchedule)
                .where(
                    AnalysisSchedule.status == AnalysisScheduleStatus.ACTIVE.value,
                    AnalysisSchedule.trigger_kind == AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE.value,
                )
                .order_by(AnalysisSchedule.created_at.asc(), AnalysisSchedule.id.asc())
            )
        ).all()
    )

    matched_ids = [
        sched.id for sched in candidates if await _schedule_depends_on_dataset(db, sched, dataset_id=dataset_id)
    ]

    if db.in_transaction():
        await db.rollback()
    if platform.in_transaction():
        await platform.rollback()

    results: list[dto.ScheduleRunItem] = []
    for sched_id in matched_ids:
        idem_key = build_idempotency_key(
            sched_id,
            "source_update",
            now=now,
            window_key=f"ds:{dataset_id.hex[:16]}:v{source_version}",
        )
        run_item = await execute_schedule_run(
            db,
            platform,
            tenant_id=tenant_id,
            schedule_id=sched_id,
            trigger_source="source_update",
            idempotency_key=idem_key,
            enqueue_only=enqueue_only,
            actor_ctx=None,
            box=box,
            settings=settings,
            clock=clock,
        )
        results.append(run_item)
    return results


async def execute_queued_schedule_run(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    schedule_id: UUID,
    run_id: UUID,
    parameter_overrides: Mapping[str, Scalar] | None = None,
    box: SecretBox,
    settings: Settings,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
    stale_running_timeout_seconds: int = _STALE_RUNNING_TIMEOUT_SECONDS,
) -> dto.ScheduleRunItem | None:
    """后台异步任务消费入口：在租户会话内幂等执行已入队的调度运行台账（含撤权复核与自动报告人工门禁）。"""
    async with (
        platform_session_factory() as platform_session,
        open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session,
    ):
        await ensure_tenant_config_loaded(tenant_id, tenant_session=tenant_session)
        if tenant_session.in_transaction():
            await tenant_session.rollback()
        if platform_session.in_transaction():
            await platform_session.rollback()

        existing = await tenant_session.get(AnalysisScheduleRun, run_id)
        if existing is None or existing.schedule_id != schedule_id:
            return None
        if existing.delivered_at is not None or existing.status in _TERMINAL_OR_HOLDING_STATUSES:
            return _to_run_item(existing, deduplicated=True)

        trigger_src: dto.TriggerSource = (
            "cron"
            if existing.trigger_source == "cron"
            else "source_update"
            if existing.trigger_source == "source_update"
            else "manual"
        )
        idem_key = existing.idempotency_key
        await tenant_session.rollback()

        return await execute_schedule_run(
            tenant_session,
            platform_session,
            tenant_id=tenant_id,
            schedule_id=schedule_id,
            trigger_source=trigger_src,
            idempotency_key=idem_key,
            enqueue_only=False,
            parameter_overrides=parameter_overrides,
            existing_run_id=run_id,
            actor_ctx=None,
            box=box,
            settings=settings,
            clock=clock,
            stale_running_timeout_seconds=stale_running_timeout_seconds,
        )


async def recover_stale_running_schedule_runs_in_tx(
    db: AsyncSession,
    *,
    now: datetime,
    stale_running_timeout_seconds: int = _STALE_RUNNING_TIMEOUT_SECONDS,
    limit: int = 100,
) -> int:
    """在单租户事务内巡检回收心跳停滞超时的僵死 running 运行记录。

    关键并发与顺序保障：
    1. 先在 SQL 层无锁按过期截止时间筛选候选，避免大量仍在续约心跳的合法长任务占满 limit 挡住后续僵死记录；
    2. 严格沿用 `_lock_schedule_and_run_fresh` 的全局锁序：先锁父调度（SKIP LOCKED），再锁运行行（SKIP LOCKED），
       跳过正在被活跃执行者持锁的记录，彻底消除 AB-BA 死锁风险；
    3. 持锁后以 `populate_existing=True` 重读最新状态与心跳再次核验；
    4. 仅当被回收运行仍为该调度最新一条运行记录时才更新 `last_run_status`/`last_run_at`，绝不覆盖更新的运行状态。
    """
    eff_limit = max(1, min(int(limit), 500))
    if stale_running_timeout_seconds > 0:
        cutoff = now - timedelta(seconds=stale_running_timeout_seconds)
        candidate_rows = (
            await db.execute(
                sa.text(
                    "SELECT id, schedule_id "
                    "FROM analysis_schedule_runs "
                    "WHERE status = :running_status "
                    "  AND delivered_at IS NULL "
                    "  AND COALESCE(started_at, created_at) <= :cutoff "
                    "  AND ("
                    "    (result_summary_json->>'heartbeat_at') IS NULL "
                    "    OR NOT ((result_summary_json->>'heartbeat_at') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T') "
                    "    OR CAST(result_summary_json->>'heartbeat_at' AS timestamptz) <= :cutoff"
                    "  ) "
                    "ORDER BY created_at ASC, id ASC "
                    "LIMIT :eff_limit"
                ),
                {
                    "running_status": AnalysisScheduleRunStatus.RUNNING.value,
                    "cutoff": cutoff,
                    "eff_limit": eff_limit,
                },
            )
        ).all()
    else:
        candidate_rows = (
            await db.execute(
                sa.select(AnalysisScheduleRun.id, AnalysisScheduleRun.schedule_id)
                .where(
                    AnalysisScheduleRun.status == AnalysisScheduleRunStatus.RUNNING.value,
                    AnalysisScheduleRun.delivered_at.is_(None),
                )
                .order_by(AnalysisScheduleRun.created_at.asc(), AnalysisScheduleRun.id.asc())
                .limit(eff_limit)
            )
        ).all()

    recovered = 0
    for candidate_run_id, candidate_schedule_id in candidate_rows:
        # 严格保持先锁父调度、再锁运行行的全局一致锁序，且双向 SKIP LOCKED 不阻塞活跃执行者
        parent_schedule = await db.scalar(
            sa.select(AnalysisSchedule)
            .where(AnalysisSchedule.id == candidate_schedule_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if parent_schedule is None:
            continue

        run_row = await db.scalar(
            sa.select(AnalysisScheduleRun)
            .where(
                AnalysisScheduleRun.id == candidate_run_id,
                AnalysisScheduleRun.schedule_id == parent_schedule.id,
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run_row is None:
            continue
        if not _is_stale_running_run(
            run_row,
            now=now,
            stale_running_timeout_seconds=stale_running_timeout_seconds,
        ):
            continue

        clean_err = "调度运行超时未完成，已由巡检自动回收"
        run_row.status = AnalysisScheduleRunStatus.FAILED.value
        run_row.delivered_at = None
        run_row.error_code = "stale_running_timeout"
        run_row.error_message = clean_err
        run_row.finished_at = now
        run_row.result_summary_json = {
            **(run_row.result_summary_json or {}),
            "delivery_count": 0,
            "stale_recovered": True,
            "stale_recovered_at": now.isoformat(),
        }

        latest_run_id = await db.scalar(
            sa.select(AnalysisScheduleRun.id)
            .where(AnalysisScheduleRun.schedule_id == parent_schedule.id)
            .order_by(AnalysisScheduleRun.created_at.desc(), AnalysisScheduleRun.id.desc())
            .limit(1)
        )
        if latest_run_id == run_row.id:
            parent_schedule.last_run_status = AnalysisScheduleRunStatus.FAILED.value
            parent_schedule.last_run_at = now
            parent_schedule.updated_at = now

        await db.flush()
        await _write_schedule_run_audit(
            db,
            actor_ctx=None,
            schedule_id=run_row.schedule_id,
            run_id=run_row.id,
            idempotency_key=run_row.idempotency_key,
            status=AnalysisScheduleRunStatus.FAILED.value,
            outcome=TenantAuditOutcome.DENIED,
            reason="stale_running_timeout",
            denied_reason=clean_err,
        )
        recovered += 1
    return recovered


async def dispatch_due_analysis_schedules(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
    limit_per_tenant: int = 100,
    stale_running_timeout_seconds: int = _STALE_RUNNING_TIMEOUT_SECONDS,
) -> int:
    """平台周期巡检入口：遍历全部就绪租户，先回收超时僵死 running，再幂等投递到期 Cron 调度至发件箱。"""
    now = read_clock(clock)
    async with platform_session_factory() as platform_session:
        tenant_rows = list(
            (
                await platform_session.scalars(
                    sa.select(Tenant).where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
                )
            ).all()
        )
        ready_tenant_ids = [
            t.id
            for t in tenant_rows
            if evaluate_tenant_access(
                exists=True,
                lifecycle_status=t.lifecycle_status,
                schema_revision=t.schema_revision,
                expected_schema_head=get_tenant_schema_head(),
                expires_at=t.expires_at,
                now=now,
            ).allowed
        ]
        await platform_session.rollback()

    total_enqueued = 0
    for tid in ready_tenant_ids:
        try:
            async with (
                platform_session_factory() as p_session,
                open_tenant_session(tid, platform_session=p_session, engine_pool=engine_pool) as t_session,
            ):
                recovered = await recover_stale_running_schedule_runs_in_tx(
                    t_session,
                    now=now,
                    stale_running_timeout_seconds=stale_running_timeout_seconds,
                    limit=limit_per_tenant,
                )
                if recovered > 0:
                    logger.warning(
                        "分析调度巡检已回收超时僵死运行记录",
                        extra={"tenant_id": str(tid), "recovered_count": recovered},
                    )
                count = await dispatch_due_cron_schedules_in_tx(
                    t_session,
                    tenant_id=tid,
                    clock=clock,
                    limit=limit_per_tenant,
                )
                # 提交已回收的僵死台账、新入队台账及已推进的 next_run_at
                await t_session.commit()
                await p_session.rollback()
                total_enqueued += count
        except Exception as exc:
            logger.warning(
                "分析定时调度巡检跳过异常租户 tenant_id=%s err=%s",
                tid,
                type(exc).__name__,
            )
    return total_enqueued


__all__ = [
    "DeliveryHook",
    "build_idempotency_key",
    "create_schedule",
    "delete_schedule",
    "dispatch_due_analysis_schedules",
    "execute_queued_schedule_run",
    "execute_schedule_run",
    "get_schedule",
    "get_schedule_run_draft",
    "list_schedule_runs",
    "list_schedules",
    "pause_schedule",
    "recover_stale_running_schedule_runs_in_tx",
    "resume_schedule",
    "review_auto_report_run",
    "trigger_on_source_update_schedules",
    "trigger_schedule_run",
    "update_schedule",
]
