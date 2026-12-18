"""数据集管理涉及授权及原始映射，不注册为 AI 工具。分析问答只可使用保护后的统计。"""

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

import polars as pl
import sqlalchemy as sa
from pydantic import JsonValue
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.analysis import AnalysisTurn, Catalog, Dataset, Facts, RowSliceEvidence
from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.analysis_access import (
    evaluate_dataset_access,
    evaluate_project_access,
    evaluate_projects_access,
    list_accessible_project_ids,
)
from app.auth.analysis_shares import (
    delete_asset_shares,
    list_assets_shares,
)
from app.auth.authorization import align_read_grants_to_snapshot, scope_filter_all
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.object_access import (
    ObjectGrantSpec,
    check_object_access,
    delete_object_grants,
    list_objects_grants,
    load_employee_department_sets,
    replace_object_grants,
)
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    ANALYSIS_CANVAS_EXECUTE,
    ANALYSIS_CANVAS_MANAGE,
    ANALYSIS_CANVAS_READ,
    ANALYSIS_DATASET_MANAGE,
    ANALYSIS_DATASET_READ,
    ANALYSIS_PYTHON_AUTHOR,
    DATA_SOURCE_MANAGE,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_store import get_active_config_store
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDatasetPolicy,
    AnalysisDraft,
    AnalysisRuleSet,
    AnalysisShareAssetType,
    AnalysisSubflow,
    CanvasDataset,
    DatasetModelAccessLevel,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.audit import TenantAuditCategory
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantObjectType
from app.engine.analytics.execution import Execution, node_upstream_plan_sha256
from app.engine.analytics.formula import formula_function_specs
from app.engine.analytics.graph import Issue, PlanGraph, _subflow_has_code_node
from app.engine.analytics.nodes import (
    DatasetNode,
    ExcelNode,
    LookupNode,
    Node,
    PythonNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
    registry,
)
from app.engine.analytics.plan import Parameter, Plan, digest
from app.modules.analysis import evidence, excel, runs
from app.modules.analysis import schemas as dto
from app.modules.analysis.autonomous_service import (
    apply_task_to_draft,
    generate_proactive_insights,
    get_autonomous_budget_summary,
    get_autonomous_task,
    get_proactive_insights,
    iter_autonomous_task_stream,
    list_autonomous_tasks,
    pause_autonomous_task,
    prepare_autonomous_task_stream,
    resume_autonomous_task,
    start_autonomous_task,
    step_autonomous_task,
    stop_autonomous_task,
    undo_last_step,
)
from app.modules.analysis.cache_service import (
    cleanup_expired_cache,
    cleanup_expired_cache_for_tenant,
    compute_frame_sha256,
    compute_scope_signature_sha256,
    detach_canvas_cache_for_delete,
    list_canvas_cache_entries,
    lookup_node_cache,
    plan_has_temp_excel,
    purge_canvas_cache,
    record_node_cache_hits,
    recycle_detached_cache_files,
    store_node_cache,
)
from app.modules.analysis.collab_service import (
    apply_canvas_three_way_merge,
    create_deliverable_review,
    decide_deliverable_review,
    get_canvas_presence,
    heartbeat_canvas_presence,
    list_deliverable_reviews,
    preview_canvas_three_way_merge,
)
from app.modules.analysis.comments_service import (
    create_node_comment,
    delete_node_comment,
    list_node_comments,
    resolve_node_comment,
)
from app.modules.analysis.conversation_context import (
    ActiveAnalysisSpec,
    AnalysisConversationContextPayload,
    ContextFieldRef,
    ContextFilterState,
    ContextValidationResult,
    LastPlanSummary,
    LastProposalSummary,
    MultiTurnFollowupResolution,
    PendingClarificationState,
    build_active_spec_from_hints,
    build_bound_context_fields,
    build_context_summary,
    build_pending_clarification_state,
    collect_referenced_fields,
    context_base_digest,
    decrypt_conversation_context,
    draft_candidate_digest,
    encrypt_conversation_context,
    is_followup_question,
    resolve_multi_turn_followup,
    validate_context_consistency,
)
from app.modules.analysis.crdt_service import (
    CanvasCrdtHub,
    advance_canvas_crdt_baseline_in_tx,
    handle_canvas_collab_websocket,
    issue_canvas_collab_ws_ticket,
    notify_canvas_crdt_baseline_changed,
    notify_canvas_crdt_deleted,
    notify_canvas_crdt_recheck,
)
from app.modules.analysis.dashboards_service import (
    create_dashboard,
    delete_dashboard,
    get_dashboard,
    list_dashboards,
    propose_dashboard,
    query_dashboard_data,
    update_dashboard,
)
from app.modules.analysis.derived_service import (
    create_derived_dataset,
    get_lineage_and_impact,
    refresh_derived_dataset,
    release_all_derived_dataset_snapshots,
)
from app.modules.analysis.export_service import (
    create_analysis_export,
    download_analysis_export,
    list_analysis_exports,
    verify_analysis_export,
)
from app.modules.analysis.file_datasets_service import (
    append_dataset_batch,
    create_file_dataset,
    delete_dataset_batch,
    list_dataset_batches,
    release_all_dataset_file_batches,
)
from app.modules.analysis.governance_service import (
    list_standalone_governance_assets as list_standalone_governance_assets,
)
from app.modules.analysis.governance_service import (
    list_standalone_governance_datasets as list_standalone_governance_datasets,
)
from app.modules.analysis.governance_service import (
    transfer_standalone_asset_owner as transfer_standalone_asset_owner,
)
from app.modules.analysis.governance_service import (
    transfer_standalone_dataset_owner as transfer_standalone_dataset_owner,
)
from app.modules.analysis.internal_shares_service import (
    list_internal_shares as list_internal_shares,
)
from app.modules.analysis.internal_shares_service import (
    replace_internal_shares as replace_internal_shares,
)
from app.modules.analysis.model_access import (
    EffectiveModelAccessDecision,
    ModelAccessPurpose,
    SourceAccessInput,
    TenantModelTierGrants,
    ensure_model_target_authorized,
    level_allows,
    min_model_access_level,
    model_access_label_zh,
    parse_model_access_level,
    required_level_for_purpose,
    resolve_effective_model_access,
    select_allowed_tier_within_ceiling,
    select_qualified_model_candidate,
    source_purpose_ceiling,
)
from app.modules.analysis.model_access import (
    inspect_tenant_model_tier_grants as inspect_tenant_model_tier_grants,
)
from app.modules.analysis.model_access import (
    read_tenant_allowed_model_access_levels as read_tenant_allowed_model_access_levels,
)
from app.modules.analysis.model_access_records_service import list_model_access_records
from app.modules.analysis.model_payloads import (
    RowSliceTier,
    build_sanitized_row_slice,
    compute_evidence_policy_scope_digest,
)
from app.modules.analysis.nl_planner import analyze_nl_proposal_question
from app.modules.analysis.node_evidence import EvidenceContext, compute_plan_digest
from app.modules.analysis.org_match_service import load_org_match_lookups
from app.modules.analysis.plan_outline import (
    PendingAnalysisPlan,
    PlanExecutionSpec,
    assess_plan_complexity,
    build_plan_outline,
    decrypt_plan_spec,
    encrypt_plan_spec,
    plan_base_digest,
    plan_catalog_digest,
    resolve_fixed_combine_plan,
)
from app.modules.analysis.projects_service import (
    create_project,
    get_project,
    list_dataset_policies,
    list_projects,
    replace_dataset_policies,
    replace_project_members,
    update_project,
)
from app.modules.analysis.proposal import Vocabulary, resolve_requested_field_bindings
from app.modules.analysis.proposal_service import (
    explain_code_node,
    known_drafts,
    link_save,
    lock_for_save,
    node_input,
    prepare_proposal,
    proposal_input,
    publish_proposal,
    purge_proposals,
    receive_proposal,
    review_proposal,
)
from app.modules.analysis.quotas_service import (
    cleanup_stale_fairness_slots,
    get_analysis_quotas_summary,
)
from app.modules.analysis.report_templates_service import (
    create_report_from_template,
    create_report_template,
    delete_report_template,
    download_report_brand_logo,
    download_report_template_image,
    get_report_brand_settings,
    get_report_template,
    list_report_templates,
    save_report_as_template,
    update_report_brand_settings,
    update_report_template,
)
from app.modules.analysis.reports_service import (
    append_finding_to_report,
    create_report,
    delete_report,
    download_report_image,
    download_staged_report_image,
    export_report_snapshot,
    get_report,
    get_report_snapshot,
    list_report_snapshots,
    list_reports,
    publish_static_report,
    render_dynamic_report,
    update_report,
    upload_report_image,
)
from app.modules.analysis.rules_service import (
    create_rule_set,
    delete_rule_set,
    diff_rule_versions,
    explain_rule_impact,
    get_rule_set,
    list_rule_sets,
    publish_rule_version,
    recommend_rule_mappings,
)
from app.modules.analysis.schedule_triggers import enqueue_source_update_schedules_in_tx
from app.modules.analysis.schedules_service import (
    create_schedule,
    delete_schedule,
    dispatch_due_analysis_schedules,
    execute_queued_schedule_run,
    execute_schedule_run,
    get_schedule,
    get_schedule_run_draft,
    list_schedule_runs,
    list_schedules,
    pause_schedule,
    resume_schedule,
    review_auto_report_run,
    trigger_on_source_update_schedules,
    trigger_schedule_run,
    update_schedule,
)
from app.modules.analysis.schemas import (
    DatasetChange,
    DatasetDefinition,
    DatasetGrant,
    DatasetItem,
    DatasetList,
    DatasetRename,
    DatasetSave,
)
from app.modules.analysis.shares_service import (
    access_public_share_link,
    build_public_share_security_headers,
    cleanup_expired_share_links_and_logs,
    cleanup_stale_public_share_rate_limit_hits,
    create_share_link,
    evaluate_public_share_embed_policy,
    list_share_link_access_logs,
    list_share_links,
    revoke_share_link,
)
from app.modules.analysis.stream import RunStream
from app.modules.analysis.subflows_service import (
    create_subflow,
    delete_subflow,
    get_subflow,
    list_subflows,
    update_subflow,
)
from app.modules.analysis.validation import (
    CANVAS_OBJECT,
    DATASET_OBJECT,
    NodeLog,
    all_columns_for_definition,
    analysis_limits,
    authorized_canvas_dependencies_batch,
    authorized_dependencies,
    authorized_dependency,
    authorized_sources,
    canvas_access,
    canvases_access_batch,
    check_constants,
    check_draft_sources,
    collect_source_refs,
    collect_verified_asset_ref_ids,
    compute_python_lineage,
    dataset_input_versions,
    dataset_versions,
    dimensions,
    draft_base,
    draft_owner,
    evaluate,
    evaluate_node_diff,
    external_view,
    field_metadata_for_definition,
    has_permission,
    invalid_plan,
    load_authorized_sources_auto,
    load_canvas,
    node_types,
    pending_sql_drafts,
    readable,
    require_permission,
    resolve_canvas_code_governance,
    resolve_draft_project_id,
    stamp_python_confirmation,
    stored_plan,
    subflow_contains_python,
    validate_candidate,
    validate_canvas_semantics_for_write,
    verify_standardize_rule_bindings,
    visible_fields_for_definition,
)
from app.modules.analysis.versions_service import (
    diff_canvas_versions,
    list_canvas_versions,
    record_canvas_version_snapshot,
    rollback_canvas_version,
)
from app.modules.analysis.workspace_overview_service import get_tenant_workspace_overview
from app.modules.audit import service as audit_service


# 不注册为 AI 工具：供平台留存清理任务统一清理过期公平调度槽位与滑窗限流历史记录（BL-034）。
async def cleanup_stale_platform_runtime_state(
    platform: AsyncSession,
    *,
    now: datetime,
) -> tuple[int, int]:
    """清理平台库过期公平调度槽位与超期公开外链限流命中记录，返回 (槽位清理数, 限流记录清理数)。"""
    slots_purged = await cleanup_stale_fairness_slots(platform)
    hits_purged = await cleanup_stale_public_share_rate_limit_hits(platform, now=now)
    return slots_purged, hits_purged


__all__ = [
    "NODE_TYPES_EXAMPLE",
    "ActiveAnalysisSpec",
    "AnalysisConversationContextPayload",
    "CanvasCrdtHub",
    "ContextFieldRef",
    "ContextFilterState",
    "ContextValidationResult",
    "EffectiveModelAccessDecision",
    "LastPlanSummary",
    "LastProposalSummary",
    "ModelAccessPurpose",
    "MultiTurnFollowupResolution",
    "PendingAnalysisPlan",
    "PendingClarificationState",
    "PlanExecutionSpec",
    "RowSliceTier",
    "SourceAccessInput",
    "TenantModelTierGrants",
    "Vocabulary",
    "access_public_share_link",
    "analysis_snapshot",
    "analysis_snapshot_with_access",
    "analyze_nl_proposal_question",
    "append_dataset_batch",
    "append_finding_to_report",
    "apply_canvas_three_way_merge",
    "apply_task_to_draft",
    "assess_plan_complexity",
    "build_active_spec_from_hints",
    "build_bound_context_fields",
    "build_context_summary",
    "build_pending_clarification_state",
    "build_plan_outline",
    "build_public_share_security_headers",
    "build_row_slice_evidence_from_receipt",
    "build_sanitized_row_slice",
    "canvases",
    "change",
    "cleanup_expired_cache",
    "cleanup_expired_cache_for_tenant",
    "cleanup_expired_share_links_and_logs",
    "cleanup_stale_platform_runtime_state",
    "collect_referenced_fields",
    "context_base_digest",
    "create_analysis_export",
    "create_dashboard",
    "create_deliverable_review",
    "create_derived_dataset",
    "create_file_dataset",
    "create_node_comment",
    "create_project",
    "create_report",
    "create_report_from_template",
    "create_report_template",
    "create_rule_set",
    "create_schedule",
    "create_share_link",
    "create_subflow",
    "decide_deliverable_review",
    "decrypt_conversation_context",
    "decrypt_plan_spec",
    "delete_dashboard",
    "delete_dataset_batch",
    "delete_node_comment",
    "delete_report",
    "delete_report_template",
    "delete_rule_set",
    "delete_schedule",
    "delete_subflow",
    "describe_analysis",
    "diff_canvas_versions",
    "diff_rule_versions",
    "discard_draft",
    "dispatch_due_analysis_schedules",
    "download_analysis_export",
    "download_report_brand_logo",
    "download_report_image",
    "download_report_template_image",
    "download_staged_report_image",
    "draft_candidate_digest",
    "encrypt_conversation_context",
    "encrypt_plan_spec",
    "ensure_model_target_authorized",
    "evaluate_public_share_embed_policy",
    "execute_queued_schedule_run",
    "execute_schedule_run",
    "explain_code_node",
    "explain_rule_impact",
    "export_report_snapshot",
    "generate_proactive_insights",
    "get_analysis_quotas_summary",
    "get_autonomous_budget_summary",
    "get_autonomous_task",
    "get_canvas",
    "get_canvas_presence",
    "get_dashboard",
    "get_draft",
    "get_lineage_and_impact",
    "get_proactive_insights",
    "get_project",
    "get_report",
    "get_report_brand_settings",
    "get_report_snapshot",
    "get_report_template",
    "get_rule_set",
    "get_schedule",
    "get_schedule_run_draft",
    "get_subflow",
    "get_tenant_workspace_overview",
    "handle_canvas_collab_websocket",
    "heartbeat_canvas_presence",
    "inspect_node_diff",
    "is_followup_question",
    "issue_canvas_collab_ws_ticket",
    "iter_autonomous_task_stream",
    "level_allows",
    "list_analysis_exports",
    "list_autonomous_tasks",
    "list_canvas_cache_entries",
    "list_canvas_runs",
    "list_canvas_versions",
    "list_dashboards",
    "list_dataset_batches",
    "list_dataset_policies",
    "list_datasets",
    "list_deliverable_reviews",
    "list_model_access_records",
    "list_node_comments",
    "list_projects",
    "list_report_snapshots",
    "list_report_templates",
    "list_reports",
    "list_rule_sets",
    "list_schedule_runs",
    "list_schedules",
    "list_share_link_access_logs",
    "list_share_links",
    "list_standalone_governance_assets",
    "list_standalone_governance_datasets",
    "list_subflows",
    "min_model_access_level",
    "model_access_label_zh",
    "modify_canvas",
    "node_input",
    "node_types",
    "parse_model_access_level",
    "pause_autonomous_task",
    "pause_schedule",
    "plan_base_digest",
    "plan_catalog_digest",
    "prepare_autonomous_task_stream",
    "prepare_proposal",
    "preview_canvas_three_way_merge",
    "preview_draft",
    "proposal_input",
    "propose_dashboard",
    "publish_proposal",
    "publish_rule_version",
    "publish_static_report",
    "purge_canvas_cache",
    "purge_proposals",
    "query_dashboard_data",
    "read_analysis_facts",
    "read_tenant_allowed_model_access_levels",
    "receive_proposal",
    "recommend_rule_mappings",
    "refresh_derived_dataset",
    "render_dynamic_report",
    "replace_dataset_policies",
    "replace_project_members",
    "required_level_for_purpose",
    "resolve_effective_model_access",
    "resolve_fixed_combine_plan",
    "resolve_multi_turn_followup",
    "resolve_node_comment",
    "resolve_requested_field_bindings",
    "resume_autonomous_task",
    "resume_schedule",
    "review_auto_report_run",
    "review_proposal",
    "revoke_share_link",
    "rollback_canvas_version",
    "run_canvas",
    "run_status",
    "save",
    "save_canvas",
    "save_draft",
    "save_report_as_template",
    "select_allowed_tier_within_ceiling",
    "select_qualified_model_candidate",
    "source_purpose_ceiling",
    "start_autonomous_task",
    "step_autonomous_task",
    "stop_autonomous_task",
    "transfer_standalone_asset_owner",
    "transfer_standalone_dataset_owner",
    "trigger_on_source_update_schedules",
    "trigger_schedule_run",
    "undo_last_step",
    "update_dashboard",
    "update_project",
    "update_report",
    "update_report_brand_settings",
    "update_report_template",
    "update_schedule",
    "update_subflow",
    "upload_report_image",
    "validate_context_consistency",
    "validate_draft",
    "verify_analysis_export",
]


async def _audit(ctx: TenantContext, db: AsyncSession, action: TenantAuditAction, target: UUID | None) -> None:
    await write_tenant_audit(
        db,
        action=action,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("数据集仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_dataset",
        target_id=target,
    )
    await db.commit()


async def grant_names_batch(
    ctx: TenantContext,
    db: AsyncSession,
    kind: ObjectGrantObjectType,
    identifiers: Sequence[UUID],
) -> dict[UUID, list[DatasetGrant]]:
    """批量加载多个对象的协作者授权及在当前组织/员工读权范围内的展示名，消除 N+1 查询。"""
    unique_ids = list(dict.fromkeys(identifiers))
    if not unique_ids:
        return {}
    grants_by_obj = await list_objects_grants(db, object_type=kind, object_ids=unique_ids)
    employee_ids = list({g.grantee_id for gs in grants_by_obj.values() for g in gs if g.grantee_type == "employee"})
    department_ids = list({g.grantee_id for gs in grants_by_obj.values() for g in gs if g.grantee_type == "department"})
    employees: dict[UUID, str] = (
        dict(
            (
                await db.execute(
                    sa.select(Employee.id, Employee.display_name).where(
                        Employee.id.in_(employee_ids),
                        scope_filter_all(
                            ctx,
                            (USER_EMPLOYEE_READ,),
                            domain_column=Employee.primary_department_id,
                            owner_column=Employee.id,
                        ),
                    )
                )
            ).all()
        )
        if employee_ids
        else {}
    )
    departments: dict[UUID, str] = (
        dict(
            (
                await db.execute(
                    sa.select(Department.id, Department.name).where(
                        Department.id.in_(department_ids),
                        scope_filter_all(
                            ctx, (ORG_DEPARTMENT_READ,), domain_column=Department.id, owner_column=sa.null()
                        ),
                    )
                )
            ).all()
        )
        if department_ids
        else {}
    )
    return {
        oid: [
            DatasetGrant.model_validate(g).model_copy(
                update={
                    "display_name": (employees if g.grantee_type == "employee" else departments).get(
                        g.grantee_id, "不可见"
                    )
                }
            )
            for g in grants_by_obj.get(oid, ())
        ]
        for oid in unique_ids
    }


async def grant_names(
    ctx: TenantContext, db: AsyncSession, kind: ObjectGrantObjectType, identifier: UUID
) -> list[DatasetGrant]:
    return (await grant_names_batch(ctx, db, kind, (identifier,))).get(identifier, [])


async def list_datasets(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
    manage_view: bool = False,
) -> DatasetList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    if not has_permission(ctx, ANALYSIS_DATASET_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权查看数据集")
    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立分析筛选数据集")
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
    manage = has_permission(ctx, ANALYSIS_DATASET_MANAGE)
    if manage_view and not manage:
        raise AppError(ErrorCode.PERMISSION_DENIED, "管理视图需要数据集管理权限")

    dataset_rows = list(
        (await db.scalars(sa.select(AnalysisDataset).order_by(AnalysisDataset.name, AnalysisDataset.id))).all()
    )
    if standalone_only:
        dataset_rows = [row for row in dataset_rows if row.project_id is None]

    # BL-060：批量预取当前主体部门集合、可读项目集合、所属项目访问能力与全部五级策略，消除列表 N+1 查询。
    dept_sets = await load_employee_department_sets(db, employee_id=ctx.employee_id)
    accessible_project_ids = await list_accessible_project_ids(db, ctx=ctx, department_sets=dept_sets)
    owner_project_ids = {row.project_id for row in dataset_rows if row.project_id is not None}
    project_access_map = (
        await evaluate_projects_access(
            db,
            ctx=ctx,
            project_ids=owner_project_ids & accessible_project_ids,
            department_sets=dept_sets,
        )
        if owner_project_ids & accessible_project_ids
        else {}
    )
    all_dataset_ids = [row.id for row in dataset_rows]
    policies_by_dataset: dict[UUID, list[AnalysisDatasetPolicy]] = {did: [] for did in all_dataset_ids}
    if all_dataset_ids:
        policy_rows = (
            await db.scalars(
                sa.select(AnalysisDatasetPolicy).where(AnalysisDatasetPolicy.dataset_id.in_(all_dataset_ids))
            )
        ).all()
        for pol in policy_rows:
            policies_by_dataset.setdefault(pol.dataset_id, []).append(pol)

    items = []
    for row in dataset_rows:
        definition = DatasetDefinition.model_validate(row.definition)
        binding = definition.external
        file_binding = definition.file
        derived_binding = definition.derived
        all_cols = all_columns_for_definition(definition)
        policy_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=row,
            target_project_id=project_id,
            required_operation="read",
            all_columns=all_cols,
            department_sets=dept_sets,
            prefetched_policies=policies_by_dataset.get(row.id, ()),
        )
        is_private_standalone = row.project_id is None and definition.kind in {"file", "derived"}
        is_owner = row.owner_employee_id == ctx.employee_id
        can_manage_this = manage and (not binding or has_permission(ctx, DATA_SOURCE_MANAGE))
        owner_proj_can_read = True
        owner_proj_can_edit = True
        if row.project_id is not None:
            proj_res = project_access_map.get(row.project_id)
            if proj_res is not None:
                owner_proj_can_read = proj_res.can_read
                owner_proj_can_edit = proj_res.can_edit_assets
            else:
                owner_proj_can_read = False
                owner_proj_can_edit = False
        # BL-056：独立私有文件集/派生集在 manage_view 下仅对所有者可见，普通全局管理码不得看到他人私有数据集。
        can_manage_in_scope = (
            manage_view
            and can_manage_this
            and owner_proj_can_read
            and (project_id is None or row.project_id == project_id)
            and (not is_private_standalone or is_owner)
        )
        if not policy_access.allowed:
            if not can_manage_in_scope:
                continue
            can_edit_item = owner_proj_can_edit
            fields = visible_fields_for_definition(definition, policy_access=None)
            masked: list[str] = []
        else:
            if policy_access.uses_legacy_object_grants:
                access = await check_object_access(
                    db,
                    ctx=ctx,
                    object_type=DATASET_OBJECT,
                    object_id=row.id,
                    owner_employee_id=row.owner_employee_id,
                    manage_permission=ANALYSIS_DATASET_MANAGE,
                )
                if not access.can_read:
                    if not can_manage_in_scope:
                        continue
                    can_edit_item = owner_proj_can_edit
                else:
                    can_edit_item = access.can_edit
            elif is_private_standalone:
                can_edit_item = (is_owner and manage) or ("edit" in policy_access.allowed_operations)
            else:
                can_edit_item = (manage and owner_proj_can_edit) or (
                    is_owner and "edit" in policy_access.allowed_operations
                )
            if not readable(ctx, definition, policy_access=policy_access) and not can_manage_in_scope:
                continue
            fields = visible_fields_for_definition(definition, policy_access=policy_access)
            masked = sorted(col for col in policy_access.masked_columns if col in fields)
        can_manage_policies_item = (
            (is_owner and manage) if is_private_standalone else (can_manage_this and owner_proj_can_edit)
        )
        can_delete_item = (is_owner and manage) if is_private_standalone else (can_manage_this and owner_proj_can_edit)
        management = None
        if can_manage_this and owner_proj_can_read and definition.kind not in ("file", "derived"):
            grants = await grant_names(ctx, db, DATASET_OBJECT, row.id)
            management = DatasetSave(
                id=row.id,
                name=row.name,
                definition=definition,
                project_id=row.project_id,
                version=row.version,
                grants=grants,
            )
        if not fields:
            continue
        person = binding.person_related if binding else (definition.kind == "employees")
        has_dept_mapping = (
            bool(binding.department_id_column or binding.employee_no_column)
            if binding
            else definition.kind in ("employees", "departments")
        )
        items.append(
            DatasetItem(
                id=row.id,
                version=row.version,
                name=row.name,
                kind=definition.kind,
                project_id=row.project_id,
                scope_migration_status=DatasetScopeMigrationStatus(row.scope_migration_status),
                columns=fields,
                field_metadata=field_metadata_for_definition(definition, fields),
                group_by=dimensions(fields),
                person_related=person,
                has_department_mapping=has_dept_mapping,
                input_version=(
                    file_binding.input_version
                    if file_binding
                    else derived_binding.snapshot_version
                    if derived_binding
                    else None
                ),
                batch_count=file_binding.batch_count if file_binding else None,
                total_rows=(
                    file_binding.total_rows if file_binding else derived_binding.total_rows if derived_binding else None
                ),
                filterable=[] if person else list(fields),
                masked_columns=masked,
                can_edit=can_edit_item,
                can_manage_policies=can_manage_policies_item,
                can_delete=can_delete_item,
                management=management,
            )
        )
    result = DatasetList(items=items, can_manage=manage)
    # 结束只读快照，再在同一租户会话单独提交审计。
    await db.rollback()
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_READ, None)
    return result


async def _locked(
    db: AsyncSession,
    dataset_id: UUID,
    ctx: TenantContext,
    *,
    for_delete: bool = False,
) -> AnalysisDataset:
    row = await db.get(AnalysisDataset, dataset_id, with_for_update=True)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    definition = DatasetDefinition.model_validate(row.definition)
    all_cols = all_columns_for_definition(definition)

    # 1. 项目归属数据集：在行锁内统一重验项目成员写权限与归档状态，严禁撤员、降级或归档后借旧对象身份绕过。
    if row.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if not proj.can_edit_assets:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色或归档状态不允许修改数据集")

    # 2. 五级策略与旧对象授权分流：仅独立旧契约数据集沿用 object_access；
    #    BL-056（ADR 0027）：独立私有文件集/派生集禁止非所有者凭全局管理码直接改名/编辑/删除。
    read_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=row,
        target_project_id=row.project_id,
        required_operation="read",
        all_columns=all_cols,
    )
    if read_access.uses_legacy_object_grants:
        access = await check_object_access(
            db,
            ctx=ctx,
            object_type=DATASET_OBJECT,
            object_id=row.id,
            owner_employee_id=row.owner_employee_id,
            manage_permission=ANALYSIS_DATASET_MANAGE,
        )
        if not access.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
        if not access.can_edit or not readable(ctx, definition):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改数据集")
        return row

    has_manage = has_permission(ctx, ANALYSIS_DATASET_MANAGE)
    edit_access = await evaluate_dataset_access(
        db,
        ctx=ctx,
        dataset=row,
        target_project_id=row.project_id,
        required_operation="edit",
        all_columns=all_cols,
    )
    if row.project_id is None and definition.kind in {"file", "derived"}:
        is_owner = row.owner_employee_id == ctx.employee_id
        if not is_owner:
            if not read_access.allowed:
                raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
            if for_delete:
                raise AppError(ErrorCode.PERMISSION_DENIED, "仅所有者可删除私有独立数据集")
            if not edit_access.allowed:
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改他人私有独立数据集")
            return row
        if not has_manage and not edit_access.allowed:
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改数据集")
        return row

    if not read_access.allowed and not has_manage:
        raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
    if not edit_access.allowed and not has_manage:
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改数据集")
    is_deptless_or_file = definition.kind in {"file", "derived"} or bool(
        definition.external and not definition.external.person_related and not definition.external.department_id_column
    )
    effective_policy = edit_access if edit_access.allowed else read_access
    if not readable(ctx, definition, policy_access=effective_policy) and not (has_manage and is_deptless_or_file):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权修改数据集")
    return row


def _check_version(row: AnalysisDataset, version: int | None) -> None:
    if version != row.version:
        raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "数据集已变更，请刷新后重试")


async def _validate_grants(db: AsyncSession, grants: list[DatasetGrant]) -> None:
    employees = {g.grantee_id for g in grants if g.grantee_type == "employee"}
    departments = {g.grantee_id for g in grants if g.grantee_type == "department"}
    if (
        len(employees) + len(departments) != len(grants)
        or any(g.include_descendants and g.grantee_type == "employee" for g in grants)
        or employees
        != set(
            await db.scalars(
                sa.select(Employee.id).where(
                    Employee.id.in_(employees), Employee.employee_type == EmployeeType.MEMBER.value
                )
            )
        )
        or departments != set(await db.scalars(sa.select(Department.id).where(Department.id.in_(departments))))
    ):
        raise AppError(ErrorCode.VALIDATION_FAILED, "请检查协作者是否有效或重复")


async def save(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: DatasetSave,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> DatasetChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_DATASET_MANAGE, clock=clock)
    ).ctx
    definition = payload.definition
    if definition.kind == "file":
        raise AppError(ErrorCode.VALIDATION_FAILED, "持久化文件数据集请通过文件保存接口创建与管理批次")
    if definition.kind == "derived":
        raise AppError(ErrorCode.VALIDATION_FAILED, "派生数据集请通过派生数据集接口创建与刷新")
    if not readable(ctx, definition):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权访问底层业务视图")
    if payload.id:
        row = await _locked(db, payload.id, ctx)
        existing_def = DatasetDefinition.model_validate(row.definition)
        if existing_def.kind == "file":
            raise AppError(ErrorCode.VALIDATION_FAILED, "持久化文件数据集请通过重命名或批次接口维护")
        if existing_def.kind == "derived":
            raise AppError(ErrorCode.VALIDATION_FAILED, "派生数据集请通过重命名或刷新接口维护")
        _check_version(row, payload.version)
        if "project_id" in payload.model_fields_set and payload.project_id != row.project_id:
            if row.project_id is not None:
                old_proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                if not old_proj.can_read:
                    raise AppError(ErrorCode.NOT_FOUND, "数据集不存在")
                if not old_proj.can_edit_assets:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权将数据集移出原项目")
            if payload.project_id is not None:
                proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
                if not proj.can_read:
                    raise AppError(ErrorCode.NOT_FOUND, "目标分析项目不存在或无权访问")
                if not proj.can_edit_assets:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权将数据集归属到目标项目")
            row.project_id = payload.project_id
        row.version += 1
    else:
        if payload.version is not None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "新数据集不应指定版本")
        if payload.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
            if not proj.can_read:
                raise AppError(ErrorCode.NOT_FOUND, "目标分析项目不存在或无权访问")
            if not proj.can_edit_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标项目中创建数据集")
        row = AnalysisDataset(id=uuid4(), owner_employee_id=ctx.employee_id, project_id=payload.project_id)
    binding = definition.external
    if (binding or row.source_id) and not has_permission(ctx, DATA_SOURCE_MANAGE):
        raise AppError(ErrorCode.PERMISSION_DENIED, "外表配置需要数据源管理权限")
    await _validate_grants(db, payload.grants)
    if binding:
        is_deptless_market = (not binding.person_related) and (not binding.department_id_column)
        await external_view(ctx, db, binding, box, settings, validate_only=is_deptless_market)
        if is_deptless_market and row.scope_migration_status == DatasetScopeMigrationStatus.NOT_APPLICABLE.value:
            # 无部门列的外部市场表强制纳入五级策略管理，绝不回退旧对象授权，未授策略前一律拒绝读取。
            row.scope_migration_status = DatasetScopeMigrationStatus.MIGRATED_EQUIVALENT.value
    row.name = payload.name
    row.source_id = binding.source_id if binding else None
    row.definition = definition.model_dump(mode="json")
    db.add(row)
    await db.flush()
    await replace_object_grants(
        db,
        object_type=DATASET_OBJECT,
        object_id=row.id,
        grants=[ObjectGrantSpec(**g.model_dump(exclude={"display_name"})) for g in payload.grants],
        granted_by_employee_id=ctx.employee_id,
        now=read_clock(clock),
    )
    if payload.id is not None:
        await enqueue_source_update_schedules_in_tx(
            db,
            tenant_id=ctx.tenant_id,
            dataset_id=row.id,
            source_version=row.version,
            actor_account_id=ctx.require_human_account_id(),
            actor_employee_id=ctx.employee_id,
            clock=clock,
        )
    result = DatasetChange(id=row.id)
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_WRITE, row.id)
    if payload.id is not None:
        await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return result


async def change(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    dataset_id: UUID,
    version: int,
    rename: DatasetRename | None,
    clock: UtcClock,
) -> DatasetChange:
    permission = ANALYSIS_DATASET_READ if rename else ANALYSIS_DATASET_MANAGE
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=permission, clock=clock)).ctx
    row = await _locked(db, dataset_id, ctx, for_delete=(rename is None))
    _check_version(row, version)
    if rename:
        row.name = rename.name
        row.version += 1
    else:
        if row.source_id and not has_permission(ctx, DATA_SOURCE_MANAGE):
            raise AppError(ErrorCode.PERMISSION_DENIED, "删除外表需要数据源管理权限")
        if await db.scalar(sa.select(CanvasDataset.canvas_id).where(CanvasDataset.dataset_id == dataset_id).limit(1)):
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先解除画布对数据集的引用")
        existing_def = DatasetDefinition.model_validate(row.definition)
        if existing_def.kind == "file":
            await release_all_dataset_file_batches(
                db, tenant_id=ctx.tenant_id, dataset_id=row.id, now=read_clock(clock)
            )
        elif existing_def.kind == "derived":
            await release_all_derived_dataset_snapshots(
                db, tenant_id=ctx.tenant_id, dataset_id=row.id, now=read_clock(clock)
            )
        await delete_object_grants(db, object_type=DATASET_OBJECT, object_id=row.id)
        await db.delete(row)
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_WRITE, dataset_id)
    if not rename:
        await notify_canvas_crdt_recheck(platform, tenant_id=ctx.tenant_id)
    return DatasetChange(id=dataset_id)


def _audit_ids(ids: set[UUID]) -> str:
    return ",".join(str(identifier) for identifier in sorted(ids))


# 只允许本人交互式预检，不向分析模型或通用助手注册。
async def inspect_excel(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.ExcelInspection,
    box: SecretBox,
    clock: UtcClock,
    disconnected: Callable[[], Awaitable[bool]],
) -> dto.ExcelPreview:
    ctx.require_human_account_id("画布仅供员工使用")
    for permission in (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE):
        require_permission(ctx, permission)
    await db.rollback()
    layout, frame = await excel.inspect(ctx, db, platform, analysis_limits(ctx), payload, disconnected)
    ctx = await _snapshot(ctx, db, platform)
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    result = excel.preview(ctx, payload, layout, frame, box, clock)
    await db.rollback()
    await _audit(ctx, db, TenantAuditAction.ANALYSIS_DATASET_READ, None)
    return result


async def _collect_evidence_policy_scope(
    ctx: TenantContext,
    db: AsyncSession,
    *,
    dataset_ids: Sequence[UUID] | frozenset[UUID] | set[UUID],
    project_id: UUID | None,
) -> tuple[str | None, frozenset[str], frozenset[str], dict[str, str], frozenset[UUID], frozenset[UUID]]:
    """收集画布依赖数据集的实时 run 策略摘要、隐藏/脱敏列、可见列标签、涉人数据集与禁签发行切片数据集集合。"""
    ids = sorted(set(dataset_ids))
    if not ids:
        return None, frozenset(), frozenset(), {}, frozenset(), frozenset()
    rows = list(
        await db.scalars(sa.select(AnalysisDataset).where(AnalysisDataset.id.in_(ids)).order_by(AnalysisDataset.id))
    )
    entries: list[dict[str, Any]] = []
    hidden_cols: set[str] = set()
    masked_cols: set[str] = set()
    col_labels: dict[str, str] = {}
    person_ds_ids: set[UUID] = set()
    row_slice_denied_ds_ids: set[UUID] = set()
    for row in rows:
        definition = DatasetDefinition.model_validate(row.definition)
        binding_cfg = definition.external
        is_person = bool(binding_cfg.person_related) if binding_cfg else definition.kind == "employees"
        if is_person:
            person_ds_ids.add(row.id)
        all_cols = all_columns_for_definition(definition)
        run_access = await evaluate_dataset_access(
            db,
            ctx=ctx,
            dataset=row,
            target_project_id=project_id,
            required_operation="run",
            all_columns=all_cols,
        )
        # 最小必要原则：仅显式策略且模型访问档位 >= sample 的非涉人来源才允许签发脱敏行切片加密凭据
        if (
            is_person
            or not run_access.allowed
            or run_access.uses_legacy_object_grants
            or not level_allows(run_access.model_access_level, DatasetModelAccessLevel.SAMPLE)
        ):
            row_slice_denied_ds_ids.add(row.id)
        hidden_cols.update(run_access.hidden_columns)
        hidden_cols.update(run_access.partially_hidden_columns)
        masked_cols.update(run_access.masked_columns)
        if run_access.allowed:
            for col in visible_fields_for_definition(definition, policy_access=run_access):
                col_labels.setdefault(col, col)
        entries.append(
            {
                "dataset_id": str(row.id),
                "allowed": bool(run_access.allowed),
                "uses_legacy": bool(run_access.uses_legacy_object_grants),
                "row_scope_mode": run_access.row_scope_mode.value,
                "allowed_row_groups": [
                    [[f.column, list(f.values)] for f in g.filters] for g in run_access.allowed_row_groups
                ],
                "allowed_dept_ids": (
                    sorted(str(d) for d in run_access.allowed_department_ids)
                    if run_access.allowed_department_ids is not None
                    else None
                ),
                "denied_dept_ids": sorted(str(d) for d in run_access.denied_department_ids),
                "denied_row_groups": [
                    [[f.column, list(f.values)] for f in g.filters] for g in run_access.denied_row_groups
                ],
                "hidden": sorted(run_access.hidden_columns),
                "partial_hidden": sorted(run_access.partially_hidden_columns),
                "masked": sorted(run_access.masked_columns),
                "model_level": run_access.model_access_level.value,
            }
        )
    digest = compute_evidence_policy_scope_digest(entries)
    return (
        digest,
        frozenset(hidden_cols),
        frozenset(masked_cols),
        col_labels,
        frozenset(person_ds_ids),
        frozenset(row_slice_denied_ds_ids),
    )


def _ancestor_flagged_nodes(
    plan: Plan,
    *,
    person_dataset_ids: frozenset[UUID],
    row_slice_denied_dataset_ids: frozenset[UUID] = frozenset(),
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """沿画布拓扑传播识别祖先含涉人数据集、临时本地 Excel 或无样本/明细策略授权的全部节点。"""
    adj: dict[str, list[str]] = {}
    for edge in plan.edges:
        adj.setdefault(edge.source, []).append(edge.target)
    person_seeds = {
        n.id for n in plan.nodes if isinstance(n, DatasetNode) and n.config.dataset_id in person_dataset_ids
    }
    denied_seeds = {
        n.id for n in plan.nodes if isinstance(n, DatasetNode) and n.config.dataset_id in row_slice_denied_dataset_ids
    }
    excel_seeds = {n.id for n in plan.nodes if isinstance(n, ExcelNode)}

    def _propagate(seeds: set[str]) -> frozenset[str]:
        visited = set(seeds)
        stack = list(seeds)
        while stack:
            curr = stack.pop()
            for nxt in adj.get(curr, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        return frozenset(visited)

    return _propagate(person_seeds), _propagate(excel_seeds), _propagate(denied_seeds)


async def analysis_snapshot_with_access(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    *,
    token: str | None = None,
    box: SecretBox | None = None,
    clock: UtcClock = utc_now,
) -> tuple[Catalog, evidence.Receipt | None, tuple[SourceAccessInput, ...]]:
    """构造分析快照并返回各依赖来源的四档模型访问摘要。仅供分析会话门禁调用，不注册为 AI 工具。"""
    ctx.require_human_account_id()
    if ctx.is_service_account or ctx.is_support_session or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅限本租户员工使用分析对话")
    for permission in (AI_ASSISTANT_USE, ANALYSIS_CANVAS_READ):
        require_permission(ctx, permission)
    can_read_datasets = has_permission(ctx, ANALYSIS_DATASET_READ)
    canvas = None
    plan = None
    if canvas_id is not None:
        canvas = await db.get(AnalysisCanvas, canvas_id)
        if not canvas or not (await canvas_access(ctx, db, canvas)).can_view:
            raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        if canvas.dataset_ids:
            require_permission(ctx, ANALYSIS_DATASET_READ)
            if await authorized_dependencies(ctx, db, canvas.dataset_ids, project_id=canvas.project_id) is None:
                raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
        plan = stored_plan(canvas)
    receipt = None
    if token is not None:
        require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
        if canvas is None or box is None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行当前画布节点")
        versions = await dataset_versions(db, canvas.dataset_ids)
        ev_policy_digest, _, _, _, _, _ = await _collect_evidence_policy_scope(
            ctx,
            db,
            dataset_ids=canvas.dataset_ids,
            project_id=canvas.project_id,
        )
        receipt = evidence.open_evidence(
            token,
            box,
            evidence.binding(
                ctx,
                canvas.id,
                canvas.version,
                versions,
                analysis_limits(ctx).threshold,
                policy_scope_digest=ev_policy_digest,
            ),
            clock,
        )
    datasets: list[Dataset] = []
    source_access_inputs: list[SourceAccessInput] = []
    target_project_id = canvas.project_id if canvas is not None else None
    summary_ready = receipt is not None and receipt.facts is not None and not receipt.facts.suppressed
    has_exec_receipt = receipt is not None and (summary_ready or receipt.row_slice is not None)
    if can_read_datasets and (canvas is None or bool(canvas.dataset_ids)):
        query = sa.select(AnalysisDataset).order_by(AnalysisDataset.id)
        if canvas is not None:
            query = query.where(AnalysisDataset.id.in_(canvas.dataset_ids))
        for row in await db.scalars(query):
            if canvas is None and not await authorized_dependency(ctx, db, row.id, project_id=target_project_id):
                continue
            definition = DatasetDefinition.model_validate(row.definition)
            binding = definition.external
            all_cols = all_columns_for_definition(definition)
            policy_access = await evaluate_dataset_access(
                db,
                ctx=ctx,
                dataset=row,
                target_project_id=target_project_id,
                required_operation="read",
                all_columns=all_cols,
            )
            if not policy_access.allowed:
                continue
            fields = visible_fields_for_definition(definition, policy_access=policy_access)
            if not fields:
                continue
            is_person_related = binding.person_related if binding else definition.kind == "employees"
            effective_policy_model = policy_access.model_access_level
            if has_exec_receipt and not policy_access.uses_legacy_object_grants:
                run_access = await evaluate_dataset_access(
                    db,
                    ctx=ctx,
                    dataset=row,
                    target_project_id=target_project_id,
                    required_operation="run",
                    all_columns=all_cols,
                )
                run_model_level = run_access.model_access_level if run_access.allowed else DatasetModelAccessLevel.NONE
                effective_policy_model = min_model_access_level(effective_policy_model, run_model_level)
            source_access_inputs.append(
                SourceAccessInput(
                    source_id=f"dataset:{row.id}",
                    source_kind=definition.kind,
                    policy_model_access_level=effective_policy_model,
                    has_explicit_policy=not policy_access.uses_legacy_object_grants,
                    uses_legacy_object_grants=policy_access.uses_legacy_object_grants,
                    person_related=is_person_related,
                    protected_summary_available=summary_ready,
                    has_masked_or_hidden_columns=bool(
                        policy_access.masked_columns
                        or policy_access.hidden_columns
                        or policy_access.partially_hidden_columns
                    ),
                )
            )
            datasets.append(
                Dataset(
                    code=f"D{len(datasets) + 1}",
                    columns={f"F{i}": kind for i, kind in enumerate(fields.values(), 1)},
                    protected=is_person_related,
                )
            )
            if len(datasets) == 99:
                break
    if plan is not None:
        source_access_inputs.extend(
            SourceAccessInput(
                source_id=f"excel:{node.id}",
                source_kind="excel",
                policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                has_explicit_policy=True,
                uses_legacy_object_grants=False,
                person_related=False,
            )
            for node in plan.nodes
            if isinstance(node, ExcelNode) and node.config.columns
        )
    refs = {node.id: f"N{i}" for i, node in enumerate(plan.nodes, 1)} if plan else {}
    return (
        Catalog.model_validate(
            {
                "datasets": tuple(datasets),
                "types": tuple(s.type for s in node_types(ctx).items),
                "nodes": {refs[n.id]: n.type for n in plan.nodes} if plan else {},
                "edges": tuple((refs[e.source], refs[e.target]) for e in plan.edges) if plan else (),
            }
        ),
        receipt,
        tuple(source_access_inputs),
    )


async def analysis_snapshot(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    *,
    token: str | None = None,
    box: SecretBox | None = None,
    clock: UtcClock = utc_now,
) -> tuple[Catalog, evidence.Receipt | None]:
    # 仅供分析会话门禁调用。工具不可指定对象、版本、凭据或运行参数。
    catalog, receipt, _ = await analysis_snapshot_with_access(ctx, db, canvas_id, token=token, box=box, clock=clock)
    return catalog, receipt


async def build_row_slice_evidence_from_receipt(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    receipt: evidence.Receipt,
    *,
    tier: RowSliceTier,
) -> tuple[RowSliceEvidence, dict[str, str]]:
    """基于实时字段策略对短时加密凭据中的脱敏行切片执行二次纵深消毒与批准列代号（F1..Fn）编码。"""
    if canvas_id is None or receipt.row_slice is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, "请先运行并选中非汇总明细输出节点后发起抽样或明细核对")
    canvas = await db.get(AnalysisCanvas, canvas_id)
    if canvas is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    plan = stored_plan(canvas)
    has_temp_excel = plan_has_temp_excel(plan)
    _, hidden_cols, masked_cols, col_labels, person_ds_ids, _ = await _collect_evidence_policy_scope(
        ctx,
        db,
        dataset_ids=canvas.dataset_ids,
        project_id=canvas.project_id,
    )
    is_person = bool(person_ds_ids)
    # 若租户缺口子集关闭了 summary 档位，严禁在样本/明细分片报文与 limitation 中夹带全表总行数统计
    summary_allowed = DatasetModelAccessLevel.SUMMARY in read_tenant_allowed_model_access_levels(ctx.tenant_id)
    sealed = receipt.row_slice
    visible_cols = [c for c in sealed.columns if c not in hidden_cols]
    col_to_code = {col: f"F{idx}" for idx, col in enumerate(visible_cols, 1) if idx <= 99}
    sliced = build_sanitized_row_slice(
        rows=sealed.rows,
        col_to_code=col_to_code,
        visible_columns=visible_cols,
        hidden_columns=hidden_cols,
        masked_columns=masked_cols,
        tier=tier,
        total_rows=sealed.total_rows if summary_allowed else None,
        person_related=is_person,
        has_temp_excel=has_temp_excel,
        include_total_rows=summary_allowed,
    )
    code_roles = {col_to_code[col]: sealed.columns[col] for col in visible_cols if col in col_to_code}
    code_labels = {col_to_code[col]: col_labels.get(col, col) for col in visible_cols if col in col_to_code}
    return (
        RowSliceEvidence(
            source="sample_records" if tier == "sample" else "detail_records",
            node=sealed.node,
            scope_kind=sliced.scope_kind,
            total_rows=sliced.total_rows if summary_allowed else None,
            returned_rows=sliced.returned_rows,
            truncated=sliced.truncated or sealed.byte_truncated,
            sample_limitation=sliced.sample_limitation,
            columns=code_roles,
            rows=sliced.rows,
        ),
        code_labels,
    )


async def describe_analysis(turn: AnalysisTurn | None) -> Catalog:
    if turn is None or turn.intent in ("facts", "sample_inspect", "detail_inspect"):
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可读取结构")
    await turn.check()
    return turn.catalog


async def read_analysis_facts(turn: AnalysisTurn | None) -> Facts:
    if turn is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可读取分析数据")
    if turn.intent == "facts" and turn.facts is not None:
        await turn.check()
        return turn.facts
    if turn.intent in ("sample_inspect", "detail_inspect") and turn.row_slice is not None:
        await turn.check()
        return Facts(node=turn.row_slice.node, suppressed=False, items=(), row_slice=turn.row_slice)
    raise AppError(ErrorCode.PERMISSION_DENIED, "当前问题不可读取汇总或明细切片")


NODE_TYPES_EXAMPLE = dto.NodeTypes(
    items=registry.specs(manage=True, author=True),
    formula_functions=formula_function_specs(),
)


async def canvases(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    identifier: UUID | None = None,
    *,
    project_id: UUID | None = None,
    standalone_only: bool = False,
) -> dto.CanvasList:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    if project_id is not None and standalone_only:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不能同时按项目与独立分析筛选画布")
    prefetched_projects = {}
    if project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
        if not proj.can_read:
            raise AppError(ErrorCode.NOT_FOUND, "分析项目不存在")
        prefetched_projects[project_id] = proj
    stmt = sa.select(AnalysisCanvas).order_by(AnalysisCanvas.updated_at.desc())
    if identifier:
        stmt = stmt.where(AnalysisCanvas.id == identifier)
    elif project_id is not None:
        stmt = stmt.where(AnalysisCanvas.project_id == project_id)
    elif standalone_only:
        stmt = stmt.where(AnalysisCanvas.project_id.is_(None))
    rows = list((await db.scalars(stmt)).all())
    items = []
    if rows:
        department_sets = (
            (set(), set())
            if ctx.is_support_session
            else await load_employee_department_sets(db, employee_id=ctx.employee_id)
        )
        access_map = await canvases_access_batch(
            ctx,
            db,
            rows,
            department_sets=department_sets,
            prefetched_projects=prefetched_projects,
        )
        readable_rows = [row for row in rows if access_map[row.id].can_view]
        authorized_ids = await authorized_canvas_dependencies_batch(
            ctx,
            db,
            [(row.id, row.dataset_ids, row.project_id) for row in readable_rows],
            department_sets=department_sets,
        )
        visible_rows = [row for row in readable_rows if row.id in authorized_ids]
        reshareable_ids = [row.id for row in visible_rows if access_map[row.id].can_reshare]
        shares_map = (
            await list_assets_shares(db, asset_type=AnalysisShareAssetType.CANVAS, asset_ids=reshareable_ids)
            if reshareable_ids
            else {}
        )
        can_manage_canvas = has_permission(ctx, ANALYSIS_CANVAS_MANAGE)
        for row in visible_rows:
            access = access_map[row.id]
            items.append(
                dto.CanvasItem.model_validate(
                    {
                        "id": row.id,
                        "project_id": row.project_id,
                        "name": row.name,
                        "version": row.version,
                        "definition": stored_plan(row),
                        "is_recipe": row.is_recipe,
                        "parameters": row.parameters,
                        "updated_at": row.updated_at,
                        "confirmations": row.confirmations,
                        "python_provenance": row.python_provenance,
                        "can_edit": access.can_edit and can_manage_canvas,
                        "is_owner": access.is_owner,
                        "can_interact": access.can_interact,
                        "can_run": access.can_run,
                        "can_export": access.can_export,
                        "can_reshare": access.can_reshare,
                        "share_count": len(shares_map.get(row.id, ())) if access.can_reshare else 0,
                    }
                )
            )
    if identifier and not items:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    return dto.CanvasList(items=items)


async def get_canvas(ctx: TenantContext, db: AsyncSession, platform: AsyncSession, identifier: UUID) -> dto.CanvasItem:
    result = await canvases(ctx, db, platform, identifier)
    return result.items[0]


# 不注册为 AI 工具：画布运行历史元数据仅供前端侧栏展示本人近期运行状态与耗时，不向 AI 暴露执行结果或业务数据。
async def list_canvas_runs(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID,
    limit: int = 20,
) -> dto.CanvasRunHistory:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    account_id = ctx.require_human_account_id("画布仅供员工使用")
    row = await db.get(AnalysisCanvas, canvas_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    access = await canvas_access(ctx, db, row)
    if (
        not access.can_view
        or await authorized_dependencies(ctx, db, row.dataset_ids, project_id=row.project_id) is None
    ):
        raise AppError(ErrorCode.NOT_FOUND, "画布不可用")
    events = await audit_service.list_actor_target_tenant_audit_events(
        db,
        category=TenantAuditCategory.DATA_ACCESS,
        actor_account_id=account_id,
        target_type="analysis_canvas",
        target_id=str(canvas_id),
        actions=[TenantAuditAction.ANALYSIS_CANVAS_EXECUTE, TenantAuditAction.ANALYSIS_RECIPE_EXECUTE],
        detail_equals={"node_type": "canvas"},
        limit=limit,
    )
    items: list[dto.CanvasRunRecord] = []
    for action, occurred_at, detail in events:
        run_id_raw = detail.get("run_id")
        state_raw = detail.get("status")
        if not isinstance(run_id_raw, str):
            continue
        if state_raw == "succeeded":
            state = "succeeded"
        elif state_raw == "failed":
            state = "failed"
        elif state_raw == "cancelled":
            state = "cancelled"
        else:
            continue
        try:
            run_id = UUID(run_id_raw)
        except ValueError:
            continue
        error_code_raw = detail.get("error_code")
        error_code: ErrorCode | None = None
        if isinstance(error_code_raw, str) and error_code_raw:
            try:
                error_code = ErrorCode(error_code_raw)
            except ValueError:
                error_code = None
        duration_raw = detail.get("duration_ms")
        duration_ms = duration_raw if isinstance(duration_raw, int) and duration_raw >= 0 else 0
        items.append(
            dto.CanvasRunRecord(
                run_id=run_id,
                state=state,
                error_code=error_code,
                duration_ms=duration_ms,
                occurred_at=occurred_at,
                is_recipe=action == TenantAuditAction.ANALYSIS_RECIPE_EXECUTE,
            )
        )
    return dto.CanvasRunHistory(items=items)


async def _finish(
    ctx: TenantContext, db: AsyncSession, row: AnalysisCanvas, confirmed: PythonNode | None = None
) -> dto.CanvasChange:
    change = dto.CanvasChange(id=row.id, version=row.version)
    await db.flush()
    await write_tenant_audit(
        db,
        action=TenantAuditAction.ANALYSIS_CANVAS_WRITE,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id("画布仅供员工使用"),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_canvas",
        target_id=row.id,
        detail={
            "dataset_ids": _audit_ids(row.dataset_ids),
            "version": row.version,
            **({"node_id": confirmed.id, "sha256": digest(confirmed.config.code)} if confirmed else {}),
        },
    )
    await db.commit()
    return change


async def save_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.CanvasSave,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.CanvasChange:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    plan = payload.definition
    graph = PlanGraph(plan)
    if graph.issues:
        raise invalid_plan(graph.issues)
    verified_refs = await collect_verified_asset_ref_ids(ctx, db, plan)
    check_constants(plan, payload.parameters, payload.name, verified_ref_ids=verified_refs)
    if payload.parameters and not payload.is_recipe:
        raise AppError(ErrorCode.VALIDATION_FAILED, "只有配方可声明参数")
    proposal = await lock_for_save(ctx, db, payload.proposal_id) if payload.proposal_id else None
    original = None
    if payload.id:
        row = await load_canvas(ctx, db, payload.id, payload.version, write=True)
        if payload.project_id is not None and payload.project_id != row.project_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, "禁止跨项目变更已保存画布的归属项目")
        original = stored_plan(row)
        row.version += 1
    else:
        if payload.version is not None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "新画布不应指定版本")
        if payload.project_id is not None:
            proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
            if not proj.can_create_assets:
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标分析项目中创建画布")
        row = AnalysisCanvas(
            id=uuid4(),
            version=1,
            created_by=ctx.employee_id,
            project_id=payload.project_id,
            confirmations={},
            dependencies=[],
        )
    if (
        await authorized_dependencies(ctx, db, row.dataset_ids | plan.dataset_ids, lock=True, project_id=row.project_id)
        is None
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    known = await known_drafts(ctx, db, plan)
    confirmations, provenance = resolve_canvas_code_governance(
        ctx,
        plan=plan,
        parameters=payload.parameters,
        original=original,
        existing_parameters=[Parameter.model_validate(p) for p in (row.parameters or [])],
        existing_confirmations=row.confirmations or {},
        existing_provenance=row.python_provenance or {},
        new_version=row.version,
        known=known,
        sql_confirmations=payload.sql_confirmations,
        clock=clock,
        auto_stamp_new_user_python=True,
    )
    await validate_canvas_semantics_for_write(
        ctx,
        db,
        platform,
        graph=graph,
        parameters=payload.parameters,
        project_id=row.project_id,
        box=box,
        settings=settings,
    )
    if payload.draft_revision:
        await _remove_draft(ctx, db, payload.id, payload.draft_revision, project_id=payload.project_id)
    row.name = payload.name
    row.dependencies = [CanvasDataset(dataset_id=k) for k in sorted(plan.dataset_ids)]
    row.definition = plan.model_dump(mode="json")
    row.is_recipe = payload.is_recipe
    row.parameters = [p.model_dump(mode="json") for p in payload.parameters]
    row.confirmations = confirmations
    row.python_provenance = provenance
    if payload.proposal_id:
        await link_save(ctx, db, payload, row, proposal)
    db.add(row)
    await db.flush()
    if ctx.employee_id is not None:
        await record_canvas_version_snapshot(
            db,
            canvas=row,
            actor_employee_id=ctx.employee_id,
            note=payload.note,
            created_at=read_clock(clock),
        )
    saved_canvas_id = row.id
    crdt_baseline = (
        await advance_canvas_crdt_baseline_in_tx(db, row, now=read_clock(clock)) if payload.id is not None else None
    )
    change_result = await _finish(ctx, db, row)
    if crdt_baseline is not None:
        await notify_canvas_crdt_baseline_changed(
            platform,
            tenant_id=ctx.tenant_id,
            canvas_id=saved_canvas_id,
            epoch=crdt_baseline[0],
            base_version=crdt_baseline[1],
            reason="saved",
        )
    return change_result


async def modify_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    identifier: UUID,
    payload: dto.CanvasVersion,
    clock: UtcClock,
    node_id: str | None = None,
    *,
    storage_root: Path | None = None,
) -> dto.CanvasChange:
    permission = ANALYSIS_PYTHON_AUTHOR if isinstance(payload, dto.Confirmation) else ANALYSIS_CANVAS_MANAGE
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=permission, clock=clock)).ctx
    row: AnalysisCanvas = await load_canvas(
        ctx, db, identifier, payload.version, write=True, owner=not isinstance(payload, dto.Confirmation)
    )
    plan = stored_plan(row)
    if await authorized_dependencies(ctx, db, row.dataset_ids, lock=True, project_id=row.project_id) is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    row.version += 1
    if isinstance(payload, dto.Confirmation):
        node = next((n for n in plan.nodes if n.id == node_id), None)
        if not isinstance(node, PythonNode) or digest(node.config.code) != payload.code_sha256:
            raise AppError(ErrorCode.VALIDATION_FAILED, "节点或代码摘要不匹配")
        row.confirmations = {**row.confirmations, node.id: stamp_python_confirmation(ctx, node, row.version, clock)}
        confirmed_canvas_id = row.id
        crdt_baseline = await advance_canvas_crdt_baseline_in_tx(db, row, now=read_clock(clock))
        change_result = await _finish(ctx, db, row, node)
        if crdt_baseline is not None:
            await notify_canvas_crdt_baseline_changed(
                platform,
                tenant_id=ctx.tenant_id,
                canvas_id=confirmed_canvas_id,
                epoch=crdt_baseline[0],
                base_version=crdt_baseline[1],
                reason="confirmed",
            )
        return change_result
    # 先显式清除该画布全部成员的节点增量缓存行，待画布删除外键 flush 通过后再安全回收托管 Parquet 文件（BL-038）。
    deleted_canvas_id = row.id
    detached_cache_files = await detach_canvas_cache_for_delete(db, canvas_id=row.id)
    await delete_asset_shares(db, asset_type=AnalysisShareAssetType.CANVAS, asset_id=row.id)
    await delete_object_grants(db, object_type=CANVAS_OBJECT, object_id=row.id)
    await db.delete(row)
    await db.flush()
    if detached_cache_files:
        await recycle_detached_cache_files(
            db,
            tenant_id=ctx.tenant_id,
            file_canvas_pairs=detached_cache_files,
            storage_root=storage_root,
            now=read_clock(clock),
        )
    change_result = await _finish(ctx, db, row)
    await notify_canvas_crdt_deleted(platform, tenant_id=ctx.tenant_id, canvas_id=deleted_canvas_id)
    return change_result


async def _snapshot(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, tracker: runs.RunTracker | None = None
) -> TenantContext:
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    if tracker:
        await tracker.protect_snapshot()
    return await align_read_grants_to_snapshot(ctx, db, platform_session=platform)


async def get_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    canvas_id: UUID | None,
    *,
    project_id: UUID | None = None,
) -> dto.DraftResponse:
    ctx = await _snapshot(ctx, db, platform)
    draft = await db.scalar(sa.select(AnalysisDraft).where(*draft_owner(ctx, canvas_id, project_id=project_id)))
    if draft is None:
        return dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)
    unavailable = dto.DraftResponse(draft=None, revision=draft.revision, conflict=False, unavailable=True)
    if not has_permission(ctx, ANALYSIS_CANVAS_MANAGE):
        return unavailable
    payload = dto.DraftContent.model_validate(draft.content)
    conflict = False
    target_project_id: UUID | None = None
    if canvas_id:
        row = await db.get(AnalysisCanvas, canvas_id)
        if (
            row is None
            or not (await canvas_access(ctx, db, row)).can_edit
            or await authorized_dependencies(ctx, db, stored_plan(row).dataset_ids, project_id=row.project_id) is None
        ):
            return unavailable
        target_project_id = row.project_id
        if not has_permission(ctx, ANALYSIS_PYTHON_AUTHOR) and any(
            isinstance(n, PythonNode) for n in stored_plan(row).nodes
        ):
            return unavailable
        conflict = row.version != payload.version
    elif payload.project_id is not None:
        proj = await evaluate_project_access(db, ctx=ctx, project_id=payload.project_id)
        if not proj.can_read or not proj.can_create_assets:
            return unavailable
        target_project_id = payload.project_id
    if any(node.type == "python" for node in payload.definition.nodes) and not has_permission(
        ctx, ANALYSIS_PYTHON_AUTHOR
    ):
        return unavailable
    ids = set(payload.dataset_versions)
    if ids and await authorized_dependencies(ctx, db, ids, project_id=target_project_id) is None:
        return unavailable
    conflict |= await dataset_versions(db, ids) != payload.dataset_versions
    return dto.DraftResponse(draft=payload, revision=draft.revision, conflict=conflict, unavailable=False)


async def _audit_draft(ctx: TenantContext, db: AsyncSession, action: TenantAuditAction, canvas_id: UUID | None) -> None:
    # 不记录个人副本、修订号和代码。审计与写入共用事务。
    await write_tenant_audit(
        db,
        action=action,
        actor_type=TenantAuditActorType.ACCOUNT,
        actor_account_id=ctx.require_human_account_id(),
        actor_employee_id=ctx.employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="analysis_draft",
        target_id=canvas_id,
    )


def _draft_conflict() -> AppError:
    return AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "个人草稿已变更，请重新打开")


async def save_draft(
    ctx: TenantContext, db: AsyncSession, platform: AsyncSession, clock: UtcClock, payload: dto.DraftWrite
) -> dto.DraftResponse:
    ctx = (
        await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_MANAGE, clock=clock)
    ).ctx
    base_row = await draft_base(ctx, db, payload)
    target_project_id = await resolve_draft_project_id(db, ctx, base_row, payload, require_create=True)
    for node in payload.definition.nodes:
        if node.type == "python":
            require_permission(ctx, ANALYSIS_PYTHON_AUTHOR)
        elif node.type == "subflow":
            steps = node.config.get("steps")
            if isinstance(steps, list):
                stack: list[object] = list(steps)
                while stack:
                    raw_step = stack.pop()
                    if not isinstance(raw_step, dict):
                        continue
                    if raw_step.get("type") == "python":
                        raise AppError(
                            ErrorCode.VALIDATION_FAILED,
                            "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
                        )
                    if raw_step.get("type") == "subflow":
                        sub_cfg = raw_step.get("config")
                        if isinstance(sub_cfg, dict) and isinstance(sub_cfg.get("steps"), list):
                            stack.extend(sub_cfg["steps"])
    await check_draft_sources(
        ctx,
        db,
        payload.dataset_versions,
        lock=True,
        project_id=target_project_id,
    )
    revision = uuid4()
    content = payload.model_dump(mode="json", exclude={"revision"})
    draft_slot_project_id = None if payload.canvas_id is not None else target_project_id
    if payload.revision:
        written = await db.scalar(
            sa.update(AnalysisDraft)
            .where(
                *draft_owner(ctx, payload.canvas_id, project_id=draft_slot_project_id),
                AnalysisDraft.revision == payload.revision,
            )
            .values(content=content, revision=revision)
            .returning(AnalysisDraft.revision)
        )
    else:
        written = await db.scalar(
            insert(AnalysisDraft)
            .values(
                account_id=ctx.require_human_account_id(),
                employee_id=ctx.employee_id,
                canvas_id=payload.canvas_id,
                project_id=draft_slot_project_id,
                content=content,
                revision=revision,
            )
            .on_conflict_do_nothing()
            .returning(AnalysisDraft.revision)
        )
    if not written:
        raise _draft_conflict()
    # 一份工作副本从创建至丢弃或提交为一次编辑，自动保存只更新修订号。
    if payload.revision is None:
        await _audit_draft(ctx, db, TenantAuditAction.ANALYSIS_DRAFT_WRITE, payload.canvas_id)
    await db.commit()
    return dto.DraftResponse(
        draft=dto.DraftContent.model_validate(content), revision=revision, conflict=False, unavailable=False
    )


async def _remove_draft(
    ctx: TenantContext,
    db: AsyncSession,
    canvas_id: UUID | None,
    revision: UUID,
    *,
    project_id: UUID | None = None,
) -> None:
    removed = await db.scalar(
        sa.delete(AnalysisDraft)
        .where(*draft_owner(ctx, canvas_id, project_id=project_id), AnalysisDraft.revision == revision)
        .returning(AnalysisDraft.revision)
    )
    if not removed:
        raise _draft_conflict()


async def discard_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    clock: UtcClock,
    canvas_id: UUID | None,
    revision: UUID,
    *,
    project_id: UUID | None = None,
) -> dto.DraftResponse:
    ctx = (await enter_tenant_write_guard(ctx, platform, db, required_permission=ANALYSIS_CANVAS_READ, clock=clock)).ctx
    await _remove_draft(ctx, db, canvas_id, revision, project_id=project_id)
    await _audit_draft(ctx, db, TenantAuditAction.ANALYSIS_DRAFT_DISCARD, canvas_id)
    await db.commit()
    return dto.DraftResponse(draft=None, revision=None, conflict=False, unavailable=False)


async def validate_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.DraftContent,
    box: SecretBox,
    settings: Settings,
) -> dto.DraftValidation:
    # BL-042：零行结构推导纳入并发槽位与公平队列限制；在只读快照内完成全部元数据读取并先回滚快照，
    # 再在读写事务上经 tracker.supervise 执行零行结构推导，既避免只读事务撞 UPDATE，又不写正式执行审计。
    async with runs.RunTracker(
        ctx,
        db,
        uuid4(),
        analysis_limits(ctx),
        payload.canvas_id,
        candidate=True,
        platform=platform,
    ) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        _row, plan, result = await validate_candidate(
            ctx,
            db,
            payload,
            box,
            settings,
            tracker=tracker,
            release_readonly_before_eval=True,
        )
        if plan and any(isinstance(n, SqlNode) for n in plan.nodes):
            # release_readonly_before_eval 回滚了前序只读快照，按需在干净新只读快照中读取已保存草稿与画布定义
            stored_row = await db.get(AnalysisCanvas, payload.canvas_id) if payload.canvas_id else None
            known = await known_drafts(ctx, db, plan, sql_only=True)
            result.sql_pending = pending_sql_drafts(plan, stored_plan(stored_row) if stored_row else None, known)
        return result


def _check_python(row: AnalysisCanvas, plan: Plan) -> None:
    for node in plan.nodes:
        if isinstance(node, SubflowNode) and subflow_contains_python(node):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
            )
        if isinstance(node, PythonNode):
            source = dto.PythonProvenance.model_validate(row.python_provenance[node.id])
            raw = row.confirmations.get(node.id)
            stamp = dto.Stamp.model_validate(raw) if raw else None
            if (
                not stamp
                or not source.version <= stamp.version <= row.version
                or source.origin != node.config.code_source
                or source.code_sha256 != digest(node.config.code)
                or stamp.confirmed_code_sha256 != source.code_sha256
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "Python 代码尚未确认")


def _restore_code(row: AnalysisCanvas | None, plan: Plan, parameters: list[Parameter]) -> Plan:
    stored = stored_plan(row) if row else None
    if stored and row:
        _check_python(row, stored)
    originals = {n.id: n for n in stored.nodes} if stored else {}
    declarations = [Parameter.model_validate(p) for p in row.parameters] if row else []
    nodes: list[Node] = []
    for node in plan.nodes:
        if isinstance(node, SubflowNode) and subflow_contains_python(node):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "子流程暂不支持内嵌 Python 节点，请在主画布使用顶层 Python 节点并逐项确认",
            )
        if isinstance(node, PythonNode | SqlNode) or (isinstance(node, SubflowNode) and _subflow_has_code_node(node)):
            original = originals.get(node.id)
            if (
                stored is None
                or original is None
                or original != node
                or compute_python_lineage(stored, declarations, node.id)
                != compute_python_lineage(plan, parameters, node.id)
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "请先正式保存代码及其上游，确认 Python 后再预览")
            nodes.append(original)
        else:
            nodes.append(node)
    return plan.model_copy(update={"nodes": nodes})


def run_stream(run_id: UUID, accept: str | None) -> RunStream | None:
    """预览与正式运行共享的响应协商，仅用于本次 HTTP 请求。"""
    return RunStream(run_id) if accept == dto.RUN_STREAM_MEDIA_TYPE else None


async def preview_draft(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.DraftPreview,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    *,
    stream: RunStream | None = None,
) -> dto.DraftResult:
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    async with runs.RunTracker(
        ctx,
        db,
        payload.run_id,
        analysis_limits(ctx),
        payload.canvas_id,
        candidate=True,
        stream=stream,
        platform=platform,
    ) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
        row, plan, validation = await validate_candidate(ctx, db, payload, box, settings)
        if validation.issues or plan is None:
            raise invalid_plan(validation.issues)
        if row is not None:
            row_access = await canvas_access(ctx, db, row)
            if not row_access.can_run:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分享权限未开放预览运行该画布",
                    detail={"reason": "canvas_run_denied"},
                )
        target_project_id = await resolve_draft_project_id(db, ctx, row, payload, require_run=True)
        restored = _restore_code(row, plan, payload.parameters)
        request = dto.Run(
            run_id=payload.run_id,
            excel_inputs=payload.excel_inputs,
            version=row.version if row else 1,
            node_id=payload.node_id,
            port=payload.port,
            parameters=payload.values,
        )
        result = await _run(
            ctx,
            db,
            restored,
            payload.parameters,
            request,
            box,
            settings,
            payload.canvas_id,
            recipe=bool(payload.parameters),
            schema_only=False,
            candidate=True,
            sample_size=payload.sample_size,
            tracker=tracker,
            clock=clock,
            project_id=target_project_id,
            platform=platform,
        )
    return dto.DraftResult(nodes=result.nodes, status=tracker.status)


async def run_canvas(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    identifier: UUID,
    request: dto.Run,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
    *,
    schema_only: bool,
    stream: RunStream | None = None,
) -> dto.AnalysisResult:
    if not schema_only:
        require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    async with (
        nullcontext()
        if schema_only
        else runs.RunTracker(
            ctx,
            db,
            request.run_id,
            analysis_limits(ctx),
            identifier,
            candidate=False,
            stream=stream,
            platform=platform,
        )
    ) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        row = await load_canvas(ctx, db, identifier, request.version)
        plan = stored_plan(row)
        if not schema_only:
            require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
            row_access = await canvas_access(ctx, db, row)
            if not row_access.can_run:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分享权限或项目角色无权运行画布",
                    detail={"reason": "canvas_run_denied"},
                )
            if row.project_id is not None and not row_access.via_internal_share:
                proj = await evaluate_project_access(db, ctx=ctx, project_id=row.project_id)
                if not proj.can_run:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权运行画布")
            _check_python(row, plan)
        parameters = [Parameter.model_validate(p) for p in row.parameters]
        result = await _run(
            ctx,
            db,
            plan,
            parameters,
            request,
            box,
            settings,
            identifier,
            recipe=row.is_recipe,
            schema_only=schema_only,
            candidate=False,
            tracker=tracker,
            clock=clock,
            project_id=row.project_id,
            platform=platform,
        )
    if tracker:
        result.status = tracker.status
    return result


# 不注册为 AI 工具：逐行差异核查可返回经授权非涉人明细行，仅面向前端人工核查接口。
async def inspect_node_diff(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    payload: dto.NodeDiffInspectRequest,
    box: SecretBox,
    settings: Settings,
    clock: UtcClock,
) -> dto.NodeDiffInspectResponse:
    """对正式画布或个人草稿的目标节点执行同次受控隔离逐行差异核查并分页返回（涉人零行外泄）。"""
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    require_permission(ctx, ANALYSIS_CANVAS_READ)
    ctx.require_human_account_id("节点逐行差异核查仅供员工使用")
    target_canvas_id = payload.draft.canvas_id if payload.candidate and payload.draft else payload.canvas_id

    async with runs.RunTracker(
        ctx,
        db,
        payload.run_id,
        analysis_limits(ctx),
        target_canvas_id,
        candidate=payload.candidate,
        stream=None,
        platform=platform,
    ) as tracker:
        ctx = await _snapshot(ctx, db, platform, tracker)
        require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
        require_permission(ctx, ANALYSIS_CANVAS_READ)

        if payload.candidate:
            assert payload.draft is not None
            row, plan, validation = await validate_candidate(ctx, db, payload.draft, box, settings)
            if validation.issues or plan is None:
                raise invalid_plan(validation.issues)
            if row is not None:
                row_access = await canvas_access(ctx, db, row)
                if not row_access.can_run:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "当前分享权限未开放运行或核查该画布",
                        detail={"reason": "canvas_run_denied"},
                    )
                if not row_access.can_interact:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "当前分享权限未开放节点差异核查交互",
                        detail={"reason": "canvas_interact_denied"},
                    )
            project_id = await resolve_draft_project_id(db, ctx, row, payload.draft, require_run=True)
            plan = _restore_code(row, plan, payload.draft.parameters)
            parameters = list(payload.draft.parameters)
            recipe = bool(parameters)
            canvas_version = row.version if row else 1
        else:
            assert payload.canvas_id is not None
            assert payload.version is not None
            row = await load_canvas(ctx, db, payload.canvas_id, payload.version)
            row_access = await canvas_access(ctx, db, row)
            if not row_access.can_run:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分享权限未开放运行或核查该画布",
                    detail={"reason": "canvas_run_denied"},
                )
            if not row_access.can_interact:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "当前分享权限未开放节点差异核查交互",
                    detail={"reason": "canvas_interact_denied"},
                )
            plan = stored_plan(row)
            project_id = row.project_id
            if project_id is not None and not row_access.via_internal_share:
                proj = await evaluate_project_access(db, ctx=ctx, project_id=project_id)
                if not proj.can_run:
                    raise AppError(ErrorCode.PERMISSION_DENIED, "当前项目角色无权运行画布")
            _check_python(row, plan)
            parameters = [Parameter.model_validate(p) for p in row.parameters]
            recipe = row.is_recipe
            canvas_version = row.version

        graph = PlanGraph(plan, payload.node_id)
        if graph.issues:
            raise invalid_plan(graph.issues)
        target_node = next((n for n in graph.order if n.id == payload.node_id), None)
        if target_node is None or payload.port not in {p.name for p in target_node.info.outputs}:
            raise invalid_plan([Issue(code="unknown_output", node_id=payload.node_id, port=payload.port)])

        dependencies = await authorized_dependencies(
            ctx,
            db,
            plan.dataset_ids,
            project_id=project_id,
            required_operation="run",
        )
        if dependencies is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
        live_dataset_versions = await dataset_versions(db, plan.dataset_ids)
        live_input_versions = await dataset_input_versions(db, plan.dataset_ids)
        await verify_standardize_rule_bindings(ctx, db, plan)

        # 涉人前置快速拦截：若目标节点为涉人补全或上游任一来源为涉人数据集，严禁读取行数据，零行外泄且不签发快照令牌。
        upstream_ds_ids = {n.config.dataset_id for n in graph.order if isinstance(n, DatasetNode)}
        if isinstance(target_node, LookupNode) or any(dependencies.get(ds_id, False) for ds_id in upstream_ds_ids):
            await db.rollback()
            return dto.NodeDiffInspectResponse(
                run_id=payload.run_id,
                node_id=target_node.id,
                node_type=target_node.type,
                supported=True,
                protected_blocked=True,
                protected_reason="涉人或受保护来源禁止查看逐行明细与行级差异，仅允许查看保护汇总与列结构。",
                page=payload.page,
                page_size=payload.page_size,
                snapshot_token=None,
            )

        diff_rule_ids: set[UUID] = set()

        def _collect_diff_subflow_rules(steps: Sequence[object], depth: int = 0) -> None:
            if depth > 16:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "子流程嵌套层级超过上限（最多 16 层）",
                    detail={"reason": "subflow_max_depth_exceeded"},
                )
            for sub_node in steps:
                if not isinstance(sub_node, Mapping):
                    continue
                sub_type = sub_node.get("type")
                sub_cfg = sub_node.get("config")
                if not isinstance(sub_cfg, Mapping):
                    continue
                if sub_type == "standardize" and isinstance(sub_cfg.get("rule_set_id"), str):
                    raw_rid = sub_cfg["rule_set_id"].strip()
                    if raw_rid:
                        diff_rule_ids.add(UUID(raw_rid))
                elif sub_type == "subflow":
                    nested = sub_cfg.get("steps")
                    if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
                        _collect_diff_subflow_rules(nested, depth + 1)

        for g_node in graph.order:
            if isinstance(g_node, StandardizeNode) and g_node.config.rule_set_id is not None:
                diff_rule_ids.add(g_node.config.rule_set_id)
            elif isinstance(g_node, SubflowNode):
                _collect_diff_subflow_rules(g_node.config.steps)

        live_rule_versions: dict[str, int] = {}
        if diff_rule_ids:
            rule_rows = (
                await db.execute(
                    sa.select(AnalysisRuleSet.id, AnalysisRuleSet.latest_version).where(
                        AnalysisRuleSet.id.in_(diff_rule_ids)
                    )
                )
            ).all()
            live_rule_versions = {str(rid): int(ver) for rid, ver in sorted(rule_rows, key=lambda pair: str(pair[0]))}

        run_req = dto.Run(
            run_id=payload.run_id,
            excel_inputs=payload.excel_inputs,
            version=canvas_version,
            node_id=payload.node_id,
            port=payload.port,
            parameters=payload.parameters,
        )
        views = await authorized_sources(
            ctx,
            db,
            graph,
            box,
            settings,
            request=run_req,
            clock=clock,
            project_id=project_id,
        )
        # 纵深防御：若任意已加载输入视图含涉人键或补全句柄，立即阻断且不计算/不返回快照摘要。
        if any(src_view.person_key is not None or src_view.lookup is not None for src_view in views.values()):
            await db.rollback()
            return dto.NodeDiffInspectResponse(
                run_id=payload.run_id,
                node_id=target_node.id,
                node_type=target_node.type,
                supported=True,
                protected_blocked=True,
                protected_reason="涉人或受保护来源禁止查看逐行明细与行级差异，仅允许查看保护汇总与列结构。",
                page=payload.page,
                page_size=payload.page_size,
                snapshot_token=None,
            )

        other_sources = {
            k: (dependencies[d] if d is not None else False) for k, d in plan.sources.items() if k not in views
        }
        limits = analysis_limits(ctx)
        org_lookups, _ = await load_org_match_lookups(
            ctx,
            db,
            platform,
            graph,
            max_rows=limits.source_max_rows,
            structure_only=False,
            execution_permissions=(ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE),
            raise_on_denied=True,
        )
        config = get_active_config_store()
        actor_account_id = ctx.require_human_account_id()

        # 内存内计算服务端主密钥 HMAC-SHA256 分页一致性令牌（零落盘、对受限源不可逆、绑定授权输入顺序/批次/参数/规则）
        view_digests: list[list[object]] = []
        for view_key, src_view in sorted(views.items(), key=lambda pair: str(pair[0])):
            frame_sha = await asyncio.to_thread(compute_frame_sha256, src_view.frame)
            view_digests.append(
                [
                    str(view_key),
                    list(src_view.frame.columns),
                    [str(dt) for dt in src_view.frame.dtypes],
                    int(src_view.frame.height),
                    frame_sha,
                ]
            )
        org_lookup_digests: list[list[object]] = []
        for lookup_node_id, lookup_frame in sorted(org_lookups.items()):
            lookup_sha = await asyncio.to_thread(compute_frame_sha256, lookup_frame)
            org_lookup_digests.append([str(lookup_node_id), int(lookup_frame.height), lookup_sha])

        tenant_cfg_ver = config.tenant_version(ctx.tenant_id)
        snapshot_payload = {
            "tenant_id": str(ctx.tenant_id),
            "account_id": str(actor_account_id),
            "employee_id": str(ctx.employee_id),
            "auth_policy_revision": int(ctx.grants.policy_version),
            "config_versions": [int(config.platform_version), int(tenant_cfg_ver) if tenant_cfg_ver is not None else 0],
            "canvas_id": str(target_canvas_id) if target_canvas_id is not None else None,
            "canvas_version": int(canvas_version),
            "candidate": bool(payload.candidate),
            "node_id": target_node.id,
            "port": payload.port,
            "plan_digest": compute_plan_digest(plan),
            "parameters": [[k, type(v).__name__, str(v)] for k, v in sorted(payload.parameters.items())],
            "dataset_versions": {
                str(k): int(v) for k, v in sorted(live_dataset_versions.items(), key=lambda p: str(p[0]))
            },
            "input_versions": {str(k): int(v) for k, v in sorted(live_input_versions.items(), key=lambda p: str(p[0]))},
            "rule_versions": live_rule_versions,
            "views": view_digests,
            "org_lookups": org_lookup_digests,
        }
        snapshot_bytes = json.dumps(
            snapshot_payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
        current_snapshot_token = box.compute_hmac_hex(
            purpose="analysis_node_diff_snapshot",
            message=snapshot_bytes,
        )
        if payload.expected_snapshot_token is not None and not hmac.compare_digest(
            current_snapshot_token, payload.expected_snapshot_token
        ):
            await db.rollback()
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "上游输入数据、文件批次、行顺序、规则版本或运行参数在翻页期间已变化，请从第 1 页重新核查。",
                detail={
                    "conflict_kind": "node_diff_snapshot_changed",
                    "reason": "node_diff_snapshot_changed",
                },
            )

        execution = Execution(
            tenant=ctx.tenant_id,
            account=actor_account_id,
            employee=ctx.employee_id,
            policy=ctx.grants.policy_version,
            config=(config.platform_version, config.tenant_version(ctx.tenant_id)),
            dataset_versions={k: (live_dataset_versions[d] if d is not None else 1) for k, d in plan.sources.items()},
            other_sources=other_sources,
            views=views,
            values=payload.parameters,
            threshold=limits.threshold,
            mode="node_diff",
            org_lookups=org_lookups,
        )
        await db.rollback()
        tracker.prepare(graph, recipe)
        diff_payload = await evaluate_node_diff(
            graph,
            parameters,
            run_req,
            views,
            limits,
            execution=execution,
            tracker=tracker,
            other_sources=other_sources,
            org_lookups=org_lookups,
            category=payload.category,
            page=payload.page,
            page_size=payload.page_size,
        )
        return dto.NodeDiffInspectResponse(
            run_id=payload.run_id,
            node_id=diff_payload.node_id,
            node_type=diff_payload.node_type,
            supported=diff_payload.supported,
            protected_blocked=diff_payload.protected_blocked,
            protected_reason=diff_payload.protected_reason,
            available_categories=list(diff_payload.available_categories),
            active_category=diff_payload.active_category,
            counts=dict(diff_payload.counts),
            columns=dict(diff_payload.columns),
            highlight_columns=list(diff_payload.highlight_columns),
            page=diff_payload.page,
            page_size=diff_payload.page_size,
            total=diff_payload.total,
            snapshot_token=None if diff_payload.protected_blocked else current_snapshot_token,
            rows=[
                dto.NodeDiffRowItem(
                    row_index=r.row_index,
                    category=r.category,
                    reason=r.reason,
                    values=dict(r.values),
                    changes=[
                        dto.NodeDiffCellChange(column=c.column, before=c.before, after=c.after) for c in r.changes
                    ],
                )
                for r in diff_payload.rows
            ],
        )


# 运行状态及取消只面向发起人，禁止注册为 AI 工具。
async def run_status(ctx: TenantContext, db: AsyncSession, identifier: UUID, *, cancel: bool) -> dto.RunStatus:
    require_permission(ctx, ANALYSIS_CANVAS_EXECUTE)
    return await runs.status(ctx, db, identifier, cancel=cancel)


async def _run(
    ctx: TenantContext,
    db: AsyncSession,
    plan: Plan,
    parameters: list[Parameter],
    request: dto.Run,
    box: SecretBox,
    settings: Settings,
    identifier: UUID | None,
    *,
    recipe: bool,
    schema_only: bool,
    candidate: bool,
    clock: UtcClock,
    tracker: runs.RunTracker | None,
    sample_size: int | None = None,
    project_id: UUID | None = None,
    platform: AsyncSession | None = None,
) -> dto.AnalysisResult:
    graph = PlanGraph(plan, request.node_id)
    if graph.issues:
        raise invalid_plan(graph.issues)
    if request.port and not any(
        n.id == request.node_id and request.port in {p.name for p in n.info.outputs} for n in graph.order
    ):
        raise invalid_plan([Issue(code="unknown_output", node_id=request.node_id, port=request.port)])
    dependencies = await authorized_dependencies(
        ctx,
        db,
        plan.dataset_ids,
        project_id=project_id,
        required_operation="read" if schema_only else "run",
    )
    if dependencies is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "画布依赖的数据集不可用")
    live_dataset_versions = await dataset_versions(db, plan.dataset_ids)
    live_input_versions = await dataset_input_versions(db, plan.dataset_ids)
    await verify_standardize_rule_bindings(ctx, db, plan)
    if not schema_only:
        if request.expected_dataset_versions is not None and request.expected_dataset_versions != live_dataset_versions:
            changed: list[JsonValue] = [
                str(did)
                for did in sorted(set(live_dataset_versions) | set(request.expected_dataset_versions))
                if live_dataset_versions.get(did) != request.expected_dataset_versions.get(did)
            ]
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "上游数据集版本已变更，请刷新后重跑",
                detail={"conflict_kind": "dataset_version_mismatch", "changed_dataset_ids": changed},
            )
        if request.expected_input_versions is not None and request.expected_input_versions != live_input_versions:
            changed_inputs: list[JsonValue] = [
                str(did)
                for did in sorted(set(live_input_versions) | set(request.expected_input_versions))
                if live_input_versions.get(did) != request.expected_input_versions.get(did)
            ]
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "上游文件数据集输入批次已变更，请刷新后重跑",
                detail={"conflict_kind": "input_version_mismatch", "changed_dataset_ids": changed_inputs},
            )
    if sample_size is not None:
        if not candidate or len(plan.nodes) != 1 or not isinstance(plan.nodes[0], DatasetNode):
            raise AppError(ErrorCode.VALIDATION_FAILED, "样例只支持单个数据集入口")
        if any(dependencies.values()):
            raise AppError(ErrorCode.PERMISSION_DENIED, "涉人数据集仅可查看结构")
    dataset_ids = _audit_ids(plan.dataset_ids)
    if schema_only and request.excel_inputs:
        raise AppError(ErrorCode.VALIDATION_FAILED, "结构推导不接受文件")
    allow_ooc = not schema_only and sample_size is None and not request.excel_inputs and not any(dependencies.values())
    views, staged_sources, ooc_workspace = await load_authorized_sources_auto(
        ctx,
        db,
        graph,
        box,
        settings,
        request=None if schema_only else request,
        clock=clock,
        project_id=project_id,
        tracker=tracker,
        allow_out_of_core=allow_ooc,
    )
    try:
        source_refs = await collect_source_refs(db, graph)
        other_sources = {
            k: (dependencies[d] if d is not None else False) for k, d in plan.sources.items() if k not in views
        }
        limits = analysis_limits(ctx)
        org_exec_perms = (ANALYSIS_CANVAS_READ,) if schema_only else (ANALYSIS_CANVAS_READ, ANALYSIS_CANVAS_EXECUTE)
        org_lookups, _ = await load_org_match_lookups(
            ctx,
            db,
            platform,
            graph,
            max_rows=limits.source_max_rows,
            structure_only=schema_only,
            execution_permissions=org_exec_perms,
            raise_on_denied=True,
        )
        source_full_counts: dict[UUID, int] = {}
        if sample_size is not None:
            ((key, source),) = views.items()
            if source.person_key is None:
                source_full_counts[key] = source.frame.height
            # 全表映射核验、授权和逐域裁剪完成后再截取，样例仍经过隔离执行和逐节点审计。
            views[key] = replace(source, frame=source.frame.head(min(sample_size, limits.max_rows)))
        cache_rule_versions: dict[UUID, int] = {}
        fallback_rule_versions: dict[UUID, int] = {}
        rule_ids: set[UUID] = set()

        def _collect_subflow_rule_ids(steps: Sequence[object], depth: int = 0) -> None:
            if depth > 16:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "子流程嵌套层级超过上限（最多 16 层）",
                    detail={"reason": "subflow_max_depth_exceeded"},
                )
            for sub_node in steps:
                if not isinstance(sub_node, Mapping):
                    continue
                sub_type = sub_node.get("type")
                sub_cfg = sub_node.get("config")
                if not isinstance(sub_cfg, Mapping):
                    continue
                if sub_type == "standardize":
                    raw_rid = sub_cfg.get("rule_set_id")
                    if raw_rid is None:
                        continue
                    if not isinstance(raw_rid, str) or not raw_rid.strip():
                        raise AppError(ErrorCode.VALIDATION_FAILED, "子流程标准化步骤包含非法 rule_set_id")
                    try:
                        rid = UUID(raw_rid.strip())
                    except ValueError as exc:
                        raise AppError(ErrorCode.VALIDATION_FAILED, "子流程标准化步骤包含无效 rule_set_id") from exc
                    rule_ids.add(rid)
                    raw_ver = sub_cfg.get("rule_version")
                    if raw_ver is not None:
                        if not isinstance(raw_ver, int) or isinstance(raw_ver, bool) or raw_ver < 1:
                            raise AppError(ErrorCode.VALIDATION_FAILED, "子流程标准化步骤包含非法 rule_version")
                        fallback_rule_versions[rid] = max(fallback_rule_versions.get(rid, 0), int(raw_ver))
                elif sub_type == "subflow":
                    nested = sub_cfg.get("steps")
                    if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
                        _collect_subflow_rule_ids(nested, depth + 1)

        for node in graph.order:
            if isinstance(node, StandardizeNode) and node.config.rule_set_id is not None:
                rid = node.config.rule_set_id
                rule_ids.add(rid)
                if node.config.rule_version is not None:
                    fallback_rule_versions[rid] = max(fallback_rule_versions.get(rid, 0), int(node.config.rule_version))
            elif isinstance(node, SubflowNode):
                _collect_subflow_rule_ids(node.config.steps)
        if rule_ids:
            rule_rows = (
                await db.execute(
                    sa.select(AnalysisRuleSet.id, AnalysisRuleSet.latest_version).where(
                        AnalysisRuleSet.id.in_(rule_ids)
                    )
                )
            ).all()
            db_rule_vers = {rid: int(ver) for rid, ver in rule_rows}
            for rid in rule_ids:
                if rid in db_rule_vers:
                    cache_rule_versions[rid] = db_rule_vers[rid]
                elif rid in fallback_rule_versions:
                    cache_rule_versions[rid] = fallback_rule_versions[rid]

        plan_digest = compute_plan_digest(plan)
        execution_mode: dto.ExecutionMode = "schema_only" if schema_only else "sample_preview" if candidate else "full"
        evidence_context = EvidenceContext(
            run_id=str(request.run_id),
            execution_mode=execution_mode,
            source_refs=source_refs,
            sample_size=sample_size,
            source_full_counts=source_full_counts,
            canvas_version=request.version if not candidate else None,
            plan_digest=plan_digest,
            rule_versions={},
        )
        binding = None
        execution = None
        if not schema_only:
            versions = live_dataset_versions
            config = get_active_config_store()
            execution = Execution(
                tenant=ctx.tenant_id,
                account=ctx.require_human_account_id(),
                employee=ctx.employee_id,
                policy=ctx.grants.policy_version,
                config=(config.platform_version, config.tenant_version(ctx.tenant_id)),
                dataset_versions={k: (versions[d] if d is not None else 1) for k, d in plan.sources.items()},
                other_sources=other_sources,
                views=views,
                values=request.parameters,
                threshold=limits.threshold,
                mode="candidate" if candidate else "preview" if request.node_id else "run",
                org_lookups=org_lookups,
            )
            # Excel 仅供本次在线查看。草稿也可能沿用正式画布编号和版本，两者均不签发问答凭据。
            ev_hidden_cols: frozenset[str] = frozenset()
            ev_masked_cols: frozenset[str] = frozenset()
            ev_person_nodes: frozenset[str] = frozenset()
            ev_excel_nodes: frozenset[str] = frozenset()
            if (
                not request.excel_inputs
                and not candidate
                and identifier is not None
                and has_permission(ctx, AI_ASSISTANT_USE)
                and not ctx.is_service_account
            ):
                (
                    ev_policy_digest,
                    ev_hidden_cols,
                    ev_masked_cols,
                    _,
                    ev_person_ds_ids,
                    ev_row_slice_denied_ds_ids,
                ) = await _collect_evidence_policy_scope(
                    ctx,
                    db,
                    dataset_ids=plan.dataset_ids,
                    project_id=project_id,
                )
                ev_person_nodes, ev_excel_nodes, ev_row_slice_denied_nodes = _ancestor_flagged_nodes(
                    plan,
                    person_dataset_ids=ev_person_ds_ids,
                    row_slice_denied_dataset_ids=ev_row_slice_denied_ds_ids,
                )
                binding = evidence.binding(
                    ctx,
                    identifier,
                    request.version,
                    versions,
                    limits.threshold,
                    policy_scope_digest=ev_policy_digest,
                )
        # BL-012 止血：外存大表路径不读节点缓存，严禁对多 GB 暂存 Parquet 重复算 SHA-256 或写入永不命中的缓存行。
        cache_eligible = (
            request.use_cache
            and staged_sources is None
            and not schema_only
            and not candidate
            and identifier is not None
            and platform is not None
            and not request.excel_inputs
            and not plan_has_temp_excel(plan)
            and not ctx.is_support_session
            and not ctx.is_service_account
        )
        cache_scope_sig: str | None = None
        live_subflow_versions: dict[UUID, int] = {}
        if cache_eligible:
            subflow_ids = {node.config.subflow_id for node in graph.order if isinstance(node, SubflowNode)}
            if subflow_ids:
                sf_rows = (
                    await db.execute(
                        sa.select(AnalysisSubflow.id, AnalysisSubflow.version).where(
                            AnalysisSubflow.id.in_(subflow_ids)
                        )
                    )
                ).all()
                db_sf_vers = {sfid: int(ver) for sfid, ver in sf_rows}
                for node in graph.order:
                    if isinstance(node, SubflowNode):
                        sfid = node.config.subflow_id
                        live_subflow_versions[sfid] = db_sf_vers.get(sfid, int(node.config.subflow_version))

            source_digests: dict[str, object] = {}
            for view_key, src_view in sorted(views.items(), key=lambda pair: str(pair[0])):
                source_digests[str(view_key)] = [
                    compute_frame_sha256(src_view.frame),
                    src_view.person_key is not None,
                    src_view.lookup is not None,
                ]
            org_lookup_digests: dict[str, str] = {
                str(node_id): compute_frame_sha256(lookup_frame)
                for node_id, lookup_frame in sorted(org_lookups.items())
            }
            cache_policy_digest, _, _, _, _, _ = await _collect_evidence_policy_scope(
                ctx,
                db,
                dataset_ids=plan.dataset_ids,
                project_id=project_id,
            )
            cache_scope_sig = compute_scope_signature_sha256(
                {
                    "employee_id": str(ctx.employee_id),
                    "auth_policy_revision": ctx.grants.policy_version,
                    "policy_scope_digest": cache_policy_digest,
                    "project_id": str(project_id) if project_id is not None else None,
                    "dataset_versions": {str(k): v for k, v in sorted(live_dataset_versions.items())},
                    "input_versions": {str(k): v for k, v in sorted(live_input_versions.items())},
                    "source_digests": source_digests,
                    "org_lookup_digests": org_lookup_digests,
                }
            )
        await db.rollback()
        if tracker:
            tracker.prepare(graph, recipe)
            preloaded_cache: dict[tuple[str, str], tuple[pl.DataFrame, dict[str, Any]]] = {}
            candidate_cache_entry_ids: dict[tuple[str, str], UUID] = {}
            if cache_eligible and staged_sources is None and cache_scope_sig is not None and identifier is not None:
                for node in graph.order:
                    if isinstance(node, DatasetNode | ExcelNode):
                        continue
                    ports_to_check = [
                        p.name
                        for p in node.info.outputs
                        if not (graph.target == node.id and request.port is not None and p.name != request.port)
                    ]
                    for pname in ports_to_check:
                        upstream_sha = node_upstream_plan_sha256(
                            plan,
                            parameters,
                            node_id=node.id,
                            port=pname,
                            values=request.parameters,
                        )
                        # 先不递增 hit_count，待 evaluate 校验兼容并实际采纳缓存帧后再统一记账（BL-038）
                        cached = await lookup_node_cache(
                            ctx,
                            db,
                            canvas_id=identifier,
                            node_id=node.id,
                            port=pname,
                            scope_signature_sha256=cache_scope_sig,
                            upstream_plan_sha256=upstream_sha,
                            dataset_versions=live_dataset_versions,
                            rule_versions=cache_rule_versions or None,
                            subflow_versions=live_subflow_versions or None,
                            min_group_size=limits.threshold,
                            storage_root=settings.file_storage_root,
                            plan=plan,
                            has_temp_excel=False,
                            clock=clock,
                            record_hit=False,
                        )
                        if cached is not None and isinstance(cached.metadata.get("node_result_meta"), dict):
                            preloaded_cache[(node.id, pname)] = (
                                cached.frame,
                                dict(cached.metadata["node_result_meta"]),
                            )
                            candidate_cache_entry_ids[(node.id, pname)] = cached.entry.id
                await db.rollback()
            result = await evaluate(
                graph,
                parameters,
                request,
                views,
                limits,
                False,
                [],
                execution=execution,
                tracker=tracker,
                other_sources=other_sources,
                org_lookups=org_lookups,
                evidence_context=evidence_context,
                preloaded_cache=preloaded_cache or None,
                staged_sources=staged_sources,
                workspace=ooc_workspace,
            )
            confirmed_hit_ids = [
                candidate_cache_entry_ids[(nr.node_id, nr.port)]
                for nr in result.nodes
                if nr.cache_hit and (nr.node_id, nr.port) in candidate_cache_entry_ids
            ]
            cache_tx_dirty = False
            try:
                if confirmed_hit_ids:
                    await record_node_cache_hits(db, entry_ids=confirmed_hit_ids, now=read_clock(clock))
                    cache_tx_dirty = True
                if (
                    cache_eligible
                    and staged_sources is None
                    and cache_scope_sig is not None
                    and identifier is not None
                    and platform is not None
                ):
                    states_map = result._states or {}
                    nodes_by_id = {n.id: n for n in graph.order}
                    for nr in result.nodes:
                        if nr.cache_hit:
                            continue
                        node_obj = nodes_by_id.get(nr.node_id)
                        if isinstance(node_obj, DatasetNode | ExcelNode):
                            continue
                        st = states_map.get((nr.node_id, nr.port))
                        if (
                            st is None
                            or nr.schema_only
                            or st.view.person_key is not None
                            or st.view.lookup is not None
                            or st.hidden
                            or plan_has_temp_excel(plan, nr.node_id)
                        ):
                            continue
                        try:
                            await store_node_cache(
                                ctx,
                                db,
                                platform,
                                canvas_id=identifier,
                                node_id=nr.node_id,
                                port=nr.port,
                                scope_signature_sha256=cache_scope_sig,
                                upstream_plan_sha256=node_upstream_plan_sha256(
                                    plan,
                                    parameters,
                                    node_id=nr.node_id,
                                    port=nr.port,
                                    values=request.parameters,
                                ),
                                dataset_versions=live_dataset_versions,
                                rule_versions=cache_rule_versions or None,
                                subflow_versions=live_subflow_versions or None,
                                min_group_size=limits.threshold,
                                storage_root=settings.file_storage_root,
                                state=st,
                                plan=plan,
                                has_temp_excel=False,
                                metadata={
                                    "node_result_meta": {
                                        "row_count": nr.row_count,
                                        "truncated": nr.truncated,
                                        "complete_frame": not bool(nr.truncated),
                                        "small_groups": nr.small_groups,
                                        "dimensions": nr.dimensions,
                                        "notes": list(st.notes),
                                        "evaluation": nr.evaluation,
                                        "node_evidence": (
                                            nr.node_evidence.model_dump(mode="json") if nr.node_evidence else None
                                        ),
                                    }
                                },
                                clock=clock,
                                commit=False,
                            )
                        except AppError as exc:
                            if (
                                isinstance(exc.detail, dict)
                                and exc.detail.get("reason") == "cache_entry_exceeds_capacity"
                            ):
                                continue
                            raise
                        cache_tx_dirty = True
                if cache_tx_dirty:
                    await db.commit()
            except BaseException:
                if db.in_transaction():
                    await db.rollback()
                raise
            if binding is not None:
                evidence.attach_evidence(
                    result,
                    plan,
                    box,
                    binding,
                    clock,
                    person_related_nodes=ev_person_nodes,
                    excel_ancestor_nodes=ev_excel_nodes,
                    row_slice_denied_nodes=ev_row_slice_denied_nodes,
                    hidden_columns=ev_hidden_cols,
                    masked_columns=ev_masked_cols,
                    run_id=request.run_id,
                    canvas_version=request.version,
                    source_refs=source_refs,
                    live_rule_versions={},
                )
            if tracker.stream:
                tracker.stream.prepare(result, tracker.status, candidate, limits.output_bytes)
            else:
                status = tracker.status.model_copy(update={"state": "succeeded"})
                response = (
                    dto.DraftResult(nodes=result.nodes, status=status)
                    if candidate
                    else dto.AnalysisResult(nodes=result.nodes, status=status)
                )
                if len(response.model_dump_json().encode()) > limits.output_bytes:
                    raise AppError(ErrorCode.ANALYSIS_LIMIT, "分析响应超过字节上限，请缩小范围")
            return result
        logs: list[NodeLog] = []
        start = monotonic()
        success = False
        try:
            result = await evaluate(
                graph,
                parameters,
                request,
                views,
                limits,
                True,
                logs,
                other_sources=other_sources,
                org_lookups=org_lookups,
                evidence_context=evidence_context,
            )
            success = True
            return result
        finally:

            async def audit(
                action: TenantAuditAction, ok: bool, elapsed: int, count: int, hidden: bool, n: Node | None = None
            ) -> None:
                await write_tenant_audit(
                    db,
                    action=action,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=ctx.require_human_account_id("画布仅供员工使用"),
                    actor_employee_id=ctx.employee_id,
                    outcome=TenantAuditOutcome.ALLOWED if ok else TenantAuditOutcome.DENIED,
                    denied_reason=None if ok else "分析执行失败",
                    target_type="analysis_draft" if candidate else "analysis_canvas",
                    target_id=identifier,
                    detail={
                        "dataset_ids": dataset_ids,
                        "node_id": n.id if n else "",
                        "node_type": "schema",
                        "sha256": digest(n.config.code)
                        if isinstance(n, PythonNode)
                        else digest(n.config.sql)
                        if isinstance(n, SqlNode)
                        else "",
                        "duration_ms": elapsed,
                        "row_count": count,
                        "suppressed": hidden,
                    },
                )

            for n, elapsed, count, hidden, ok in logs:
                await audit(TenantAuditAction.ANALYSIS_NODE_EXECUTE, ok, elapsed, count, hidden, n)
            await audit(
                TenantAuditAction.ANALYSIS_RECIPE_EXECUTE if recipe else TenantAuditAction.ANALYSIS_CANVAS_EXECUTE,
                success,
                int((monotonic() - start) * 1000),
                sum(log[2] for log in logs),
                any(log[3] for log in logs),
            )
            await db.commit()
    finally:
        if ooc_workspace is not None:
            ooc_workspace.cleanup()
